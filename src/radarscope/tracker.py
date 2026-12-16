"""Tracks of moving bodies, from the demo's moving points. No I/O.

Per frame: the moving points of the last ``pool_s`` seconds are grouped (two points within
``eps_m`` on the floor plane belong together, single linkage), each group gives one
measurement (its SNR-weighted centre), and a constant-velocity Kalman filter per track follows
it. Association is greedy by distance inside a gate. A track is confirmed after ``confirm``
hits and removed after ``miss_s`` without one.

This is the standard recipe for point-cloud radar (cluster, then track with a Kalman filter).
It is not TI's group tracker. Limits: two people closer than ``eps_m`` are one group, and a
person who stands still has no moving points, so the track ends and the still-target stage
takes over.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

import numpy as np


@dataclass(frozen=True)
class TrackerSettings:
    eps_m: float = 0.6  # points closer than this on the floor plane are one body
    min_points: int = 6  # a group needs this many points in the pool (a walker gave 20 to 30, ghosts 4 to 6)
    pool_s: float = 0.4
    gate_m: float = 1.0  # a measurement farther than this from a track's prediction starts a new track
    confirm: int = 5  # hits before a track is reported
    shadow_deg: float = 20.0  # a weaker track behind a stronger one within this angle is its shadow
    max_abs_z_m: float = 1.6  # points farther above or below the radar are not a body (ceiling paths reached +2.7 m)
    fov_deg: float = 60.0  # half of the antenna's azimuth field of view
    miss_s: float = 1.0  # a track without a measurement for this long is removed
    accel: float = 3.0  # m/s^2, process noise: how hard a person can change speed
    meas_sd_m: float = 0.25
    trail_s: float = 30.0


@dataclass
class Track:
    id: int
    x: np.ndarray  # state: x, y, vx, vy
    P: np.ndarray
    z: float
    z_lo: float
    z_hi: float
    hits: int = 1
    age_s: float = 0.0
    missed_s: float = 0.0
    points: int = 0
    radial_ms: float = 0.0
    shadow: bool = False
    trail: deque = field(default_factory=deque)

    def to_json(self) -> dict:
        x, y, vx, vy = (float(v) for v in self.x)
        return {
            "id": self.id, "x": round(x, 2), "y": round(y, 2), "z": round(self.z, 2),
            "vx": round(vx, 2), "vy": round(vy, 2), "speed_ms": round(float(np.hypot(vx, vy)), 2),
            "radial_ms": round(self.radial_ms, 2), "range_m": round(float(np.hypot(x, y)), 2),
            "azimuth_deg": round(float(np.degrees(np.arctan2(x, y))), 1),
            "z_lo": round(self.z_lo, 2), "z_hi": round(self.z_hi, 2), "points": self.points,
            "age_s": round(self.age_s, 1), "coasting": self.missed_s > 0, "shadow": bool(self.shadow),
            "trail": [[round(a, 2), round(b, 2)] for a, b in list(self.trail)[::2]],
        }


def groups(xy: np.ndarray, eps: float) -> np.ndarray:
    """Group label per point: single linkage with distance ``eps``."""
    n = len(xy)
    label = -np.ones(n, int)
    near = np.hypot(xy[:, None, 0] - xy[None, :, 0], xy[:, None, 1] - xy[None, :, 1]) <= eps
    g = 0
    for i in range(n):
        if label[i] >= 0:
            continue
        todo = [i]
        label[i] = g
        while todo:
            j = todo.pop()
            for k in np.flatnonzero(near[j] & (label < 0)):
                label[k] = g
                todo.append(int(k))
        g += 1
    return label


@dataclass
class Tracker:
    dt: float
    settings: TrackerSettings = field(default_factory=TrackerSettings)

    def __post_init__(self) -> None:
        self.tracks: list[Track] = []
        self.ended: list[Track] = []
        self.pool: deque[np.ndarray] = deque(maxlen=max(1, round(self.settings.pool_s / self.dt)))
        self._next = 1
        dt, q = self.dt, self.settings.accel**2
        self.F = np.array([[1, 0, dt, 0], [0, 1, 0, dt], [0, 0, 1, 0], [0, 0, 0, 1]], float)
        g = np.array([[dt * dt / 2, 0], [0, dt * dt / 2], [dt, 0], [0, dt]])
        self.Q = g @ g.T * q
        self.H = np.array([[1, 0, 0, 0], [0, 1, 0, 0]], float)
        self.R = np.eye(2) * self.settings.meas_sd_m**2

    def push(self, moving: np.ndarray, snr: np.ndarray) -> list[Track]:
        """``moving``: (n, 4) x, y, z, radial speed of this frame's moving points. Returns confirmed tracks."""
        s = self.settings
        if len(moving):
            ok = (np.abs(moving[:, 2]) <= s.max_abs_z_m) & (np.abs(np.arctan2(moving[:, 0], moving[:, 1])) <= np.radians(s.fov_deg))
            moving, snr = moving[ok], snr[ok]
        self.pool.append(np.column_stack([moving, snr]) if len(moving) else np.zeros((0, 5)))
        pts = np.concatenate(list(self.pool))
        meas = []
        if len(pts) >= s.min_points:
            lab = groups(pts[:, :2], s.eps_m)
            for g in range(lab.max() + 1):
                p = pts[lab == g]
                if len(p) < s.min_points:
                    continue
                w = 10 ** (p[:, 4] / 10)
                c = (p[:, :3] * w[:, None]).sum(axis=0) / w.sum()
                lo, hi = np.percentile(p[:, 2], [10, 90])
                meas.append((c, float(lo), float(hi), len(p), float(np.median(p[:, 3]))))
        for t in self.tracks:
            t.x = self.F @ t.x
            t.P = self.F @ t.P @ self.F.T + self.Q
            t.age_s += self.dt
        # greedy association, nearest pair first
        pairs = sorted(((float(np.hypot(*(t.x[:2] - m[0][:2]))), i, j) for i, t in enumerate(self.tracks) for j, m in enumerate(meas)))
        used_t: set[int] = set()
        used_m: set[int] = set()
        for d, i, j in pairs:
            if d > s.gate_m or i in used_t or j in used_m:
                continue
            used_t.add(i)
            used_m.add(j)
            t, (c, lo, hi, n, vr) = self.tracks[i], meas[j]
            S = self.H @ t.P @ self.H.T + self.R
            K = t.P @ self.H.T @ np.linalg.inv(S)
            t.x = t.x + K @ (c[:2] - self.H @ t.x)
            t.P = (np.eye(4) - K @ self.H) @ t.P
            t.z, t.z_lo, t.z_hi = 0.7 * t.z + 0.3 * float(c[2]), 0.7 * t.z_lo + 0.3 * lo, 0.7 * t.z_hi + 0.3 * hi
            t.hits += 1
            t.missed_s, t.points, t.radial_ms = 0.0, n, vr
        for i, t in enumerate(self.tracks):
            if i not in used_t:
                t.missed_s += self.dt
                t.x[2:] *= 0.6  # no measurement: the body probably slows down, so the prediction must not run away
                t.points = 0
        for j, (c, lo, hi, n, vr) in enumerate(meas):
            if j not in used_m:
                self.tracks.append(Track(self._next, np.array([c[0], c[1], 0.0, 0.0]), np.diag([0.25, 0.25, 1.0, 1.0]),
                                         float(c[2]), lo, hi, points=n, radial_ms=vr,
                                         trail=deque(maxlen=int(s.trail_s / self.dt))))
                self._next += 1
        # an unconfirmed track dies at its first miss
        alive = [t for t in self.tracks if t.missed_s <= (s.miss_s if t.hits >= s.confirm else 0.0)]
        # confirmed tracks that ended in this frame: where a body stopped moving (or left)
        self.ended = [t for t in self.tracks if t not in alive and t.hits >= s.confirm and not t.shadow]
        self.tracks = alive
        out = [t for t in self.tracks if t.hits >= s.confirm]
        for t in out:
            t.trail.append((float(t.x[0]), float(t.x[1])))
            # a weaker track behind a stronger one in the same direction: a second path of the same body
            # (the wave reaches it by way of a wall) is the likely cause, so it is not counted as a person
            az, r = np.arctan2(t.x[0], t.x[1]), np.hypot(t.x[0], t.x[1])
            t.shadow = any(o is not t and o.points >= 2 * t.points and np.hypot(o.x[0], o.x[1]) < r
                           and abs(np.arctan2(o.x[0], o.x[1]) - az) < np.radians(s.shadow_deg) for o in out)
        return out
