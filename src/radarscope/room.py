"""Room model: what a fixed radar can say about the room, accumulated over frames and kept on disk.

Layers:

  image       The complex zero-Doppler azimuth heatmap, averaged over every frame since the
              last reset (coherent: a static return gains 10 log10(N) dB over noise), then
              imaged per range bin with a Capon beamformer on forward-backward smoothed
              sub-arrays of 5 of the 8 azimuth antennas. Range x azimuth only, no height.
  reflectors  The demo's static points, grouped by range bin and by angle cell (15 deg
              azimuth x 30 deg elevation). A group seen in at least ``min_share`` of the
              frames is one reflector at the group's mean range and mean angles.
  ceiling     A flat surface returns only where the beam meets it at a right angle. For a
              ceiling that is straight up, so its range is its height above the radar. The
              candidate is the strongest reflector that is seen in at least 90 % of the
              frames and points at least 45 deg upward. It is a candidate, not a detection:
              a lamp or a shelf above the radar gives the same return.
  walked      Voxels that held moving points: space a moving body occupied.
  dwell       Floor cells that held a still target, with the seconds they held it.

Range is sharp (one bin, 4.4 cm in the packaged profiles). Angle is coarse: 15 deg in
azimuth, 58 deg in elevation (IWR6843LEVM user guide). Nothing here is calibrated.

The model is saved as one ``.npz`` file per profile, because the profiles detect with
different thresholds and their frame shares do not mix. Names that a person gives to
places (annotations) are kept in their own JSON file and survive a reset.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from .pipeline import Settings, Target, moving_points
from .profile import Profile
from .protocol import Frame

log = logging.getLogger("radarscope.room")

FORMAT = 2
CEILING_MIN_ELEVATION_DEG = 45.0
CEILING_MIN_SHARE = 0.9


def capon_image(mean: np.ndarray, n_theta: int = 91, sub: int = 5) -> tuple[np.ndarray, np.ndarray]:
    """Power (dB over the image median) on (range bin, sin azimuth), and the sin axis."""
    n_ant = mean.shape[1]
    sin = np.linspace(-1, 1, n_theta)
    a = np.exp(1j * np.pi * np.outer(np.arange(sub), sin))
    J = np.eye(sub)[::-1]
    out = np.zeros((len(mean), n_theta))
    for i, m in enumerate(mean):
        R = np.zeros((sub, sub), complex)
        for k in range(n_ant - sub + 1):
            s = m[k : k + sub][:, None]
            R += s @ s.conj().T + J @ s.conj() @ s.T @ J
        R /= 2 * (n_ant - sub + 1)
        R += np.eye(sub) * (0.05 * np.trace(R).real / sub + 1e-9)
        out[i] = 1.0 / np.einsum("it,ij,jt->t", a.conj(), np.linalg.inv(R), a).real
    med = float(np.median(out))
    return 10 * np.log10(out / med) if med > 0 else np.zeros_like(out), sin


@dataclass
class RoomModel:
    profile: Profile
    settings: Settings = field(default_factory=Settings)
    profile_name: str = ""
    min_share: float = 0.3
    min_frames: int = 25
    voxel_m: float = 0.2
    voxel_min: int = 5
    dwell_min_s: float = 10.0

    def __post_init__(self) -> None:
        self.r0 = int(np.ceil(self.settings.r_min_m / self.profile.range_bin_m))
        self.r1 = min(self.profile.n_range_bins, int(self.settings.r_max_m / self.profile.range_bin_m))
        self.reset()

    def reset(self) -> None:
        self.frames = 0
        self.started_unix = time.time()
        self.az_sum = np.zeros((self.r1 - self.r0, 8), np.complex128)
        # per group: n, sum range, sum az, sum el, sum snr, sum az^2, sum el^2
        self.groups: dict[tuple[int, int, int], list[float]] = {}
        self.voxels: dict[tuple[int, int, int], int] = {}
        self.dwell: dict[tuple[int, int], float] = {}

    # -- accumulate ----------------------------------------------------------------

    def add(self, frame: Frame, stills: list[Target] | None = None) -> None:
        s = self.settings
        self.frames += 1
        if frame.azimuth is not None:
            self.az_sum += frame.azimuth[self.r0 : self.r1]
        for t in stills or ():
            k2 = (int(round(t.x / self.voxel_m)), int(round(t.y / self.voxel_m)))
            self.dwell[k2] = self.dwell.get(k2, 0.0) + self.profile.frame_period_s
        p = frame.points
        if not len(p):
            return
        keep, moving = moving_points(p, s.point_speed_min, s.r_min_m, s.leak_range_m)
        r = np.linalg.norm(p[:, :3], axis=1)
        static = keep & ~moving & (r <= s.r_max_m)
        az = np.degrees(np.arctan2(p[:, 0], p[:, 1]))
        el = np.degrees(np.arcsin(np.clip(p[:, 2] / np.maximum(r, 1e-6), -1, 1)))
        snr = frame.side[:, 0] if len(frame.side) == len(p) else np.zeros(len(p))
        seen = set()
        for j in np.flatnonzero(static):
            key = (int(round(r[j] / self.profile.range_bin_m)), int(round(az[j] / 15)), int(round(el[j] / 30)))
            if key in seen:
                continue  # one detection per group and frame, so n counts frames
            seen.add(key)
            g = self.groups.setdefault(key, [0.0] * 7)
            a, e = float(az[j]), float(el[j])
            g[0] += 1; g[1] += float(r[j]); g[2] += a; g[3] += e; g[4] += float(snr[j]); g[5] += a * a; g[6] += e * e
        for j in np.flatnonzero(moving & (r <= s.r_max_m)):
            k = tuple(int(v) for v in np.round(p[j, :3] / self.voxel_m))
            self.voxels[k] = self.voxels.get(k, 0) + 1

    # -- read ----------------------------------------------------------------------

    def reflectors(self) -> list[dict]:
        need = max(self.min_frames, self.min_share * self.frames)
        out = []
        for g in self.groups.values():
            n = g[0]
            if n < need:
                continue
            rng, az, el = g[1] / n, g[2] / n, g[3] / n
            ca, ce = np.cos(np.radians(el)), np.sin(np.radians(el))
            out.append({
                "x": round(float(rng * ca * np.sin(np.radians(az))), 2),
                "y": round(float(rng * ca * np.cos(np.radians(az))), 2),
                "z": round(float(rng * ce), 2),
                "range_m": round(rng, 3), "az_deg": round(az, 1), "el_deg": round(el, 1),
                "sd_az": round(float(np.sqrt(max(g[5] / n - az * az, 0.0))), 1),
                "sd_el": round(float(np.sqrt(max(g[6] / n - el * el, 0.0))), 1),
                "snr": round(g[4] / n, 1), "share": round(n / self.frames, 2),
            })
        return out

    @staticmethod
    def ceiling(reflectors: list[dict]) -> dict | None:
        up = [r for r in reflectors if r["el_deg"] >= CEILING_MIN_ELEVATION_DEG and r["share"] >= CEILING_MIN_SHARE]
        if not up:
            return None
        best = max(up, key=lambda r: r["snr"])
        near = [r["range_m"] for r in up if abs(r["range_m"] - best["range_m"]) <= 0.15]
        return {"height_m": best["range_m"], "low_m": round(min(near), 3), "high_m": round(max(near), 3),
                "snr": best["snr"], "el_deg": best["el_deg"], "reflectors": len(near)}

    def snapshot(self) -> dict:
        out: dict = {"profile": self.profile_name, "frames": self.frames, "started_unix": self.started_unix,
                     "seconds": round(self.frames * self.profile.frame_period_s, 1),
                     "image": None, "reflectors": [], "ceiling": None, "walked": [], "dwell": [], "voxel_m": self.voxel_m}
        if self.frames == 0:
            return out
        db, sin = capon_image(self.az_sum / self.frames)
        out["image"] = {
            "db": np.clip(np.round(db), 0, 60).astype(int).tolist(),
            "ranges": np.round(np.arange(self.r0, self.r1) * self.profile.range_bin_m, 3).tolist(),
            "sin": np.round(sin, 4).tolist(),
        }
        out["reflectors"] = self.reflectors()
        out["ceiling"] = self.ceiling(out["reflectors"])
        v = self.voxel_m
        out["walked"] = [[round(k[0] * v, 1), round(k[1] * v, 1), round(k[2] * v, 1), c]
                         for k, c in self.voxels.items() if c >= self.voxel_min]
        out["dwell"] = [[round(k[0] * v, 1), round(k[1] * v, 1), round(sec)] for k, sec in self.dwell.items() if sec >= self.dwell_min_s]
        return out

    # -- disk ----------------------------------------------------------------------

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp.npz")
        meta = {"format": FORMAT, "profile": self.profile_name, "frames": self.frames, "started_unix": self.started_unix,
                "range_bin_m": self.profile.range_bin_m, "r0": self.r0, "r1": self.r1, "voxel_m": self.voxel_m}
        np.savez_compressed(
            tmp, meta=json.dumps(meta), az_sum=self.az_sum,
            group_keys=np.array(list(self.groups.keys()), np.int32).reshape(-1, 3),
            group_vals=np.array(list(self.groups.values()), np.float64).reshape(-1, 7),
            voxel_keys=np.array(list(self.voxels.keys()), np.int32).reshape(-1, 3),
            voxel_vals=np.array(list(self.voxels.values()), np.int64),
            dwell_keys=np.array(list(self.dwell.keys()), np.int32).reshape(-1, 2),
            dwell_vals=np.array(list(self.dwell.values()), np.float64),
        )
        os.replace(tmp, path)

    def load(self, path: Path) -> bool:
        """Continue a saved model. False (and an empty model) when the file does not fit."""
        if not path.exists():
            return False
        try:
            with np.load(path) as z:
                meta = json.loads(str(z["meta"]))
                same = (meta.get("format") == FORMAT and meta["r0"] == self.r0 and meta["r1"] == self.r1
                        and abs(meta["range_bin_m"] - self.profile.range_bin_m) < 1e-9 and meta["voxel_m"] == self.voxel_m)
                if not same:
                    log.warning("ignored %s: it was made with another profile geometry or format", path.name)
                    return False
                self.frames, self.started_unix = int(meta["frames"]), float(meta["started_unix"])
                self.az_sum = z["az_sum"].astype(np.complex128)
                self.groups = {tuple(int(v) for v in k): [float(x) for x in val]
                               for k, val in zip(z["group_keys"], z["group_vals"], strict=True)}
                self.voxels = {tuple(int(v) for v in k): int(c) for k, c in zip(z["voxel_keys"], z["voxel_vals"], strict=True)}
                self.dwell = {tuple(int(v) for v in k): float(c) for k, c in zip(z["dwell_keys"], z["dwell_vals"], strict=True)}
        except (OSError, ValueError, KeyError) as e:
            log.warning("ignored %s: %s", path.name, e)
            self.reset()
            return False
        return True


@dataclass
class Annotations:
    """Names a person gave to places in the room. One JSON file, rewritten on every change."""

    path: Path | None  # None: memory only
    items: list[dict] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.path is not None and self.path.exists():
            try:
                self.items = json.loads(self.path.read_text())
            except (OSError, ValueError) as e:
                log.warning("ignored %s: %s", self.path.name, e)

    def add(self, label: str, x: float, y: float, z: float) -> dict:
        item = {"id": max((i["id"] for i in self.items), default=0) + 1, "label": label,
                "x": round(x, 2), "y": round(y, 2), "z": round(z, 2), "created_unix": time.time()}
        self.items.append(item)
        self._write()
        return item

    def remove(self, item_id: int) -> bool:
        n = len(self.items)
        self.items = [i for i in self.items if i["id"] != item_id]
        if len(self.items) == n:
            return False
        self._write()
        return True

    def _write(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.items, indent=2) + "\n")
        os.replace(tmp, self.path)
