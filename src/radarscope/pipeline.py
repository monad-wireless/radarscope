"""Per-frame processing and the scene classifier.

Two inputs per frame, both from the out-of-box demo:

  points   the demo's own detections (x, y, z, radial speed). One Doppler bin is 0.81 m/s
           in the presence profile, so a point with a non-zero speed is a body that moves
           at walking pace. With firmware clutter removal off, every strong static return
           also leaks into the two neighbouring Doppler bins: the demo reports it three
           times at one range, at -0.81, 0 and +0.81 m/s. ``moving_points`` drops those.
  azimuth  one complex value per range bin and per azimuth virtual antenna (8 of them,
           half a wavelength apart), zero Doppler. The static part is removed here,
           across frames. Two range x azimuth maps come out, in dB over their own median:
             activity  frame-to-frame change, smoothed over about 1 s (display only)
             micro     power in the breathing band over the last ``window_s`` seconds

Classifier, in priority order:

  moving           at least ``moving_points_min`` moving points in the last second.
                   Position: their median (3D).
  still_breathing  no mover for ``quiet_s``, a micro-map cell at least ``micro_db`` over
                   the median, and its band-limited complex signal repeats: the highest
                   autocorrelation peak is at least ``acf_min``. Rate = 60 / that lag.
  still_presence   the same cell without a repeating signal.
  empty            none of these.

The breathing rate uses the complex signal, not a projection onto one axis: when the
chest moves more than a quarter wavelength (1.25 mm at 60 GHz) a projection folds the
motion and can show twice the rate, and the complex signal keeps the fundamental period.

Every threshold is a field of ``Settings``. They were set on one evening of captures in
one room and are provisional.
"""

from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, field

import numpy as np

from .profile import Profile
from .protocol import Frame

SCENES = ("empty", "still_presence", "still_breathing", "moving", "scan")


@dataclass(frozen=True)
class Settings:
    r_min_m: float = 0.5  # closer returns are TX-to-RX coupling
    r_max_m: float = 5.0
    n_angle: int = 64
    window_s: float = 24.0
    min_window_s: float = 12.0
    band_lo_hz: float = 0.1
    band_hi_hz: float = 0.7
    rate_min_per_min: float = 6.0
    rate_max_per_min: float = 40.0
    activity_ema: float = 0.3
    point_speed_min: float = 0.4  # m/s; half a Doppler bin
    leak_range_m: float = 0.1  # a moving point this close in range to a static point is leakage
    moving_points_min: int = 5  # moving points in the last second that make a mover
    micro_db: float = 18.0  # a still target: micro map cell this far over the map median
    acf_min: float = 0.7  # band-limited noise reached 0.67 (99th percentile) in the test capture
    acf_release: float = 0.55  # a place that reports a rate keeps it down to this score (no flicker at the threshold)
    quiet_s: float = 4.0  # a still target is reported this long after the last mover
    max_targets: int = 3
    suppress_m: float = 0.5
    grid_x_m: float = 3.0
    grid_step_m: float = 0.1
    trail_s: float = 30.0  # length of a mover's trail
    trail_gap_s: float = 3.0  # a trail ends after this long without a mover
    track_jump_m: float = 1.2  # a mover this far from the track starts a new track


@dataclass
class Target:
    kind: str  # "moving" | "still"
    range_m: float
    azimuth_deg: float
    x: float
    y: float
    z: float | None  # movers only: the azimuth heatmap has no elevation
    strength: float  # movers: points in the last second; still: dB over the micro-map median
    breath_per_min: float | None = None
    breath_quality: float | None = None
    # movers: the body as the points show it. z_lo/z_hi and width are the 10th to 90th percentile
    # of the moving points in the last second; trail is the smoothed path, oldest first.
    z_lo: float | None = None
    z_hi: float | None = None
    width: float | None = None
    trail: list[list[float]] | None = None
    dwell_s: float | None = None  # still: seconds this place has held a still target without a break


@dataclass
class State:
    t: float
    frame_number: int
    lost_frames: int
    scene: str
    ready: bool  # False until the window holds min_window_s of frames
    targets: list[Target]
    points: list[list[float]]  # x, y, z, v, snr, moving(0|1); leakage points removed
    maps: dict | None = None  # present on map updates (about 1 per second)
    breath: dict | None = None  # on map updates: waveform of the still target whose motion repeats best

    def to_json(self) -> dict:
        return asdict(self)


def moving_points(points: np.ndarray, speed_min: float, r_min: float, leak_range: float) -> tuple[np.ndarray, np.ndarray]:
    """Masks (keep, moving) over ``points``. ``keep`` drops coupling and Doppler leakage."""
    if not len(points):
        z = np.zeros(0, bool)
        return z, z
    r = np.linalg.norm(points[:, :3], axis=1)
    fast = np.abs(points[:, 3]) >= speed_min
    static_r = r[~fast]
    leak = fast & (np.abs(r[:, None] - static_r[None, :]) <= leak_range).any(axis=1) if len(static_r) else np.zeros(len(r), bool)
    keep = (r >= r_min) & ~leak
    return keep, keep & fast


def bandpass(y: np.ndarray, fs: float, lo: float, hi: float) -> np.ndarray:
    """Zero-phase band limit of a complex series along axis 0 (both frequency signs kept)."""
    f = np.fft.fft(y - y.mean(axis=0), axis=0)
    freq = np.abs(np.fft.fftfreq(len(y), 1 / fs))
    f[(freq < lo) | (freq > hi)] = 0
    return np.fft.ifft(f, axis=0)


def acf_rate(y: np.ndarray, fs: float, lo_per_min: float, hi_per_min: float) -> tuple[float | None, float]:
    """Rate (per minute) and height of the highest autocorrelation peak of complex ``y``."""
    y = y - y.mean()
    n = len(y)
    e = float(np.vdot(y, y).real)
    if e <= 0:
        return None, 0.0
    f = np.fft.fft(y, 2 * n)
    acf = np.fft.ifft(np.abs(f) ** 2).real[:n] / e
    lo = max(2, int(np.floor(fs * 60 / hi_per_min)))
    hi = min(n // 2, int(np.ceil(fs * 60 / lo_per_min)))
    if hi - lo < 2:
        return None, 0.0
    seg = acf[lo : hi + 1]
    k = int(np.argmax(seg))
    if k == 0 or k == len(seg) - 1:
        return None, float(seg[k])  # no local maximum inside the allowed lags
    a, b, c = float(seg[k - 1]), float(seg[k]), float(seg[k + 1])
    denom = a - 2 * b + c
    shift = 0.5 * (a - c) / denom if denom != 0 else 0.0
    return float(60.0 * fs / (lo + k + shift)), float(b)


def principal_axis(y: np.ndarray) -> np.ndarray:
    """Real projection of a complex series onto its axis of largest variance, unit peak."""
    y = y - y.mean()
    _, v = np.linalg.eigh(np.cov(np.vstack([y.real, y.imag])))
    x = y.real * v[0, 1] + y.imag * v[1, 1]
    peak = np.abs(x).max()
    return x / peak if peak > 0 else x


@dataclass
class Pipeline:
    profile: Profile
    settings: Settings = field(default_factory=Settings)
    classify: bool = True  # False for a profile whose points include noise (room scan): scene "scan"

    def __post_init__(self) -> None:
        s, p = self.settings, self.profile
        if not p.azimuth_heatmap or p.clutter_removal:
            raise ValueError("the pipeline needs the azimuth heatmap on and firmware clutter removal off")
        self.fs = p.frame_rate_hz
        self.r0 = int(np.ceil(s.r_min_m / p.range_bin_m))
        self.r1 = min(p.n_range_bins, int(s.r_max_m / p.range_bin_m))
        self.ranges = np.arange(self.r0, self.r1) * p.range_bin_m
        k = np.arange(-s.n_angle // 2, s.n_angle // 2)
        self.sin_az = 2.0 * k / s.n_angle
        self.az_deg = np.degrees(np.arcsin(np.clip(self.sin_az, -1, 1)))
        self.W = int(round(s.window_s * self.fs))
        self.min_frames = int(round(s.min_window_s * self.fs))
        self.every = max(1, int(round(self.fs)))
        R = self.r1 - self.r0
        self.buf = np.zeros((self.W, R, 8), np.complex64)
        self.n = 0
        self.prev: np.ndarray | None = None
        self.prev_fno: int | None = None
        self.first_fno: int | None = None
        self.last_mover_n: int | None = None
        self.recent: deque[np.ndarray] = deque(maxlen=self.every)  # moving points, last second
        self.activity = np.zeros((R, s.n_angle), np.float32)
        self.scene = "empty"
        self.targets: list[Target] = []
        self._stills: list[Target] = []
        self.trail: deque[tuple[float, float, float]] = deque(maxlen=int(s.trail_s * self.fs))
        self._dwell: dict[tuple[int, int], float] = {}
        self._repeating: set[tuple[int, int]] = set()
        # top-view grid: nearest (range, angle) cell for each (x, y) cell
        xs = np.arange(-s.grid_x_m, s.grid_x_m + 1e-9, s.grid_step_m)
        ys = np.arange(0.0, s.r_max_m + 1e-9, s.grid_step_m)
        gx, gy = np.meshgrid(xs, ys)
        gr = np.hypot(gx, gy)
        self.grid_valid = (gr >= self.ranges[0]) & (gr <= self.ranges[-1])
        self.grid_ri = np.clip(np.round(gr / p.range_bin_m).astype(int) - self.r0, 0, R - 1)
        gsin = np.divide(gx, gr, out=np.zeros_like(gx), where=gr > 0)
        self.grid_ai = np.clip(np.round(gsin * s.n_angle / 2).astype(int) + s.n_angle // 2, 0, s.n_angle - 1)
        self.grid_meta = {"x0": float(xs[0]), "y0": 0.0, "step": s.grid_step_m, "nx": len(xs), "ny": len(ys)}

    # -- helpers -------------------------------------------------------------------

    def _beamform(self, z: np.ndarray) -> np.ndarray:
        return np.fft.fftshift(np.fft.fft(z, self.settings.n_angle, axis=-1), axes=-1)

    def _window(self, last: int | None = None) -> np.ndarray:
        if self.n < self.W:
            w = self.buf[: self.n]
        else:
            i = self.n % self.W
            w = np.concatenate([self.buf[i:], self.buf[:i]])
        return w if last is None else w[-last:]

    @staticmethod
    def _db_over_median(m: np.ndarray) -> np.ndarray:
        med = float(np.median(m))
        if med <= 0:
            return np.zeros_like(m, dtype=np.float32)
        return (10 * np.log10(np.maximum(m, med * 1e-3) / med)).astype(np.float32)

    def _peaks(self, db: np.ndarray, threshold: float) -> list[tuple[int, int, float]]:
        s = self.settings
        work = db.copy()
        out = []
        dr = int(round(s.suppress_m / self.profile.range_bin_m))
        for _ in range(s.max_targets):
            ri, ai = np.unravel_index(int(np.argmax(work)), work.shape)
            v = float(work[ri, ai])
            if v < threshold:
                break
            out.append((int(ri), int(ai), v))
            work[max(0, ri - dr) : ri + dr + 1, :] = -np.inf  # one target per range band
        return out

    def _grid(self, db: np.ndarray) -> list[list[int]]:
        g = np.where(self.grid_valid, db[self.grid_ri, self.grid_ai], 0.0)
        return np.clip(np.round(g), 0, 60).astype(int).tolist()

    # -- one frame -----------------------------------------------------------------

    def push(self, frame: Frame) -> State:
        s = self.settings
        if frame.azimuth is None:
            raise ValueError("frame has no azimuth heatmap; check guiMonitor in the profile")
        z = frame.azimuth[self.r0 : self.r1]
        if self.first_fno is None:
            self.first_fno = frame.frame_number
        lost = frame.frame_number - self.first_fno - self.n

        consecutive = self.prev is not None and frame.frame_number == self.prev_fno + 1
        if consecutive:
            p = np.abs(self._beamform(z - self.prev)) ** 2
            self.activity = (s.activity_ema * p + (1 - s.activity_ema) * self.activity).astype(np.float32)
        self.prev, self.prev_fno = z, frame.frame_number
        self.buf[self.n % self.W] = z
        self.n += 1

        # movers, from the demo's points
        pts = frame.points
        keep, moving = moving_points(pts, s.point_speed_min, s.r_min_m, s.leak_range_m)
        self.recent.append(pts[moving])
        mv = np.concatenate(list(self.recent)) if self.recent else pts[:0]
        movers: list[Target] = []
        if self.classify and len(mv) >= s.moving_points_min:
            x, y, zz = (float(v) for v in np.median(mv[:, :3], axis=0))
            # one track: smooth toward the new median, or start again after a jump
            if self.trail and np.hypot(x - self.trail[-1][0], y - self.trail[-1][1]) <= s.track_jump_m:
                px, py, pz = self.trail[-1]
                x, y, zz = 0.5 * (px + x), 0.5 * (py + y), 0.5 * (pz + zz)
            else:
                self.trail.clear()
            self.trail.append((x, y, zz))
            lo, hi = (float(v) for v in np.percentile(mv[:, 2], [10, 90]))
            xl, xh = (float(v) for v in np.percentile(mv[:, 0], [10, 90]))
            path = list(self.trail)[::-2][::-1]  # every second point, the newest always
            movers.append(Target("moving", round(float(np.hypot(x, y)), 2), round(float(np.degrees(np.arctan2(x, y))), 1),
                                 round(x, 2), round(y, 2), round(zz, 2), float(len(mv)),
                                 z_lo=round(lo, 2), z_hi=round(hi, 2), width=round(xh - xl, 2),
                                 trail=[[round(a, 2), round(b, 2), round(c, 2)] for a, b, c in path]))
            self.last_mover_n = self.n
        elif self.trail and self.last_mover_n is not None and self.n - self.last_mover_n > s.trail_gap_s * self.fs:
            self.trail.clear()

        quiet = self.n - self.last_mover_n if self.last_mover_n is not None else self.n
        ready = self.n >= self.min_frames
        maps = breath = None
        if self.n % self.every == 0 and consecutive:
            act_db = self._db_over_median(self.activity)
            # range_*: the strongest direction per range bin, for the range-over-time picture
            maps = {"activity": self._grid(act_db),
                    "range_activity": np.clip(np.round(act_db.max(axis=1)), 0, 60).astype(int).tolist()}
            self._stills = []
            if self.classify and ready and quiet >= max(self.min_frames, int(s.quiet_s * self.fs)):
                self._stills, micro_db, breath = self._still_targets(min(quiet, self.W))
                maps["micro"] = self._grid(micro_db)
                maps["range_micro"] = np.clip(np.round(micro_db.max(axis=1)), 0, 60).astype(int).tolist()
            # dwell: a place keeps its seconds only while a still target is there at every update
            dwell: dict[tuple[int, int], float] = {}
            for t in self._stills:
                key = (int(round(t.range_m / 0.3)), int(round(t.azimuth_deg / 15)))
                dwell[key] = self._dwell.get(key, 0.0) + self.every / self.fs
                t.dwell_s = round(dwell[key], 1)
            self._dwell = dwell
        if movers:
            self._stills = []
        stills = self._stills

        if not self.classify:
            scene = "scan"
        elif movers:
            scene = "moving"
        elif any(t.breath_per_min is not None for t in stills):
            scene = "still_breathing"
        elif stills:
            scene = "still_presence"
        else:
            scene = "empty"
        self.scene, self.targets = scene, movers + stills

        side = frame.side if len(frame.side) == len(pts) else np.zeros((len(pts), 2), np.float32)
        points = np.round(np.column_stack([pts[keep], side[keep, 0], moving[keep]]), 2).tolist() if keep.any() else []
        return State(frame.t_host, frame.frame_number, lost, scene, ready, self.targets, points, maps, breath)

    def _still_targets(self, n_frames: int) -> tuple[list[Target], np.ndarray, dict | None]:
        """Still targets over the last ``n_frames`` (the frames since the last mover)."""
        s = self.settings
        zw = self._window(n_frames)
        b = bandpass(self._beamform(zw - zw.mean(axis=0)), self.fs, s.band_lo_hz, s.band_hi_hz)  # (T, R, A)
        micro_db = self._db_over_median((np.abs(b) ** 2).sum(axis=0))
        out: list[Target] = []
        breath = None
        repeating: set[tuple[int, int]] = set()
        for ri, ai, db in self._peaks(micro_db, s.micro_db):
            r, sin = float(self.ranges[ri]), float(self.sin_az[ai])
            t = Target("still", round(r, 2), round(float(self.az_deg[ai]), 1), round(r * sin, 2),
                       round(r * float(np.sqrt(max(0.0, 1 - sin * sin))), 2), None, round(db, 1))
            y = b[:, ri, ai]
            rate, qual = acf_rate(y, self.fs, s.rate_min_per_min, s.rate_max_per_min)
            key = (int(round(t.range_m / 0.3)), int(round(t.azimuth_deg / 15)))
            if rate is not None and qual >= (s.acf_release if key in self._repeating else s.acf_min):
                t.breath_per_min, t.breath_quality = round(rate, 1), round(qual, 2)
                repeating.add(key)
            if breath is None or qual > breath["quality"]:  # show the target whose motion repeats best
                breath = {
                    "wave": np.round(principal_axis(y), 3).tolist(),
                    "dt": 1 / self.fs,
                    "range_m": t.range_m,
                    "azimuth_deg": t.azimuth_deg,
                    "rate": t.breath_per_min,
                    "quality": round(qual, 2),
                }
            out.append(t)
        self._repeating = repeating
        return out, micro_db, breath
