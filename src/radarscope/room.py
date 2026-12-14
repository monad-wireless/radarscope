"""Room model: what a fixed radar can say about the static room, accumulated over frames.

Three layers:

  image       The complex zero-Doppler azimuth heatmap, averaged over every frame since the
              last reset (coherent: a static return gains 10 log10(N) dB over noise), then
              imaged per range bin with a Capon beamformer on forward-backward smoothed
              sub-arrays of 5 of the 8 azimuth antennas. Range x azimuth only, no height.
  reflectors  The demo's static points, grouped by range bin and by angle cell (15 deg
              azimuth x 30 deg elevation). A group seen in at least ``min_share`` of the
              frames is one reflector at the group's mean position. The mean over many
              detections is what makes the coarse angle usable.
  walked      Voxels that held moving points: space a moving body occupied.

Range is sharp (one bin, 4.4 cm in the packaged profiles). Angle is coarse: 15 deg in
azimuth, 58 deg in elevation (IWR6843LEVM user guide). Nothing here is calibrated.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from .pipeline import Settings, moving_points
from .profile import Profile
from .protocol import Frame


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

    def __post_init__(self) -> None:
        self.r0 = int(np.ceil(self.settings.r_min_m / self.profile.range_bin_m))
        self.r1 = min(self.profile.n_range_bins, int(self.settings.r_max_m / self.profile.range_bin_m))
        self.reset()

    def reset(self) -> None:
        self.frames = 0
        self.az_sum = np.zeros((self.r1 - self.r0, 8), np.complex128)
        self.groups: dict[tuple[int, int, int], list[float]] = {}  # n, sx, sy, sz, ssnr, sxx, szz
        self.voxels: dict[tuple[int, int, int], int] = {}

    def add(self, frame: Frame) -> None:
        s = self.settings
        self.frames += 1
        if frame.azimuth is not None:
            self.az_sum += frame.azimuth[self.r0 : self.r1]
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
            x, y, z = (float(v) for v in p[j, :3])
            g[0] += 1; g[1] += x; g[2] += y; g[3] += z; g[4] += float(snr[j]); g[5] += x * x; g[6] += z * z
        for j in np.flatnonzero(moving & (r <= s.r_max_m)):
            k = tuple(int(v) for v in np.round(p[j, :3] / self.voxel_m))
            self.voxels[k] = self.voxels.get(k, 0) + 1

    def snapshot(self) -> dict:
        out: dict = {"profile": self.profile_name, "frames": self.frames, "seconds": round(self.frames * self.profile.frame_period_s, 1),
                     "image": None, "reflectors": [], "walked": [], "voxel_m": self.voxel_m}
        if self.frames == 0:
            return out
        db, sin = capon_image(self.az_sum / self.frames)
        out["image"] = {
            "db": np.clip(np.round(db), 0, 60).astype(int).tolist(),
            "ranges": np.round(np.arange(self.r0, self.r1) * self.profile.range_bin_m, 3).tolist(),
            "sin": np.round(sin, 4).tolist(),
        }
        need = max(self.min_frames, self.min_share * self.frames)
        for g in self.groups.values():
            n = g[0]
            if n < need:
                continue
            x, y, z = g[1] / n, g[2] / n, g[3] / n
            out["reflectors"].append({
                "x": round(x, 2), "y": round(y, 2), "z": round(z, 2), "snr": round(g[4] / n, 1),
                "share": round(n / self.frames, 2),
                "sd_x": round(float(np.sqrt(max(g[5] / n - x * x, 0.0))), 2),
                "sd_z": round(float(np.sqrt(max(g[6] / n - z * z, 0.0))), 2),
            })
        out["walked"] = [[round(k[0] * self.voxel_m, 1), round(k[1] * self.voxel_m, 1), round(k[2] * self.voxel_m, 1), c]
                         for k, c in self.voxels.items() if c >= self.voxel_min]
        return out
