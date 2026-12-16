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
from .tracker import Tracker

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
    parked_s: float = 45.0  # how long a place where a track ended counts as a person without other evidence
    # A still target behind a nearer one within this angle is a second return of the same body, not a person.
    # Measured 2026-12-16, one person, 15 min: three still targets (2.51, 3.57, 4.72 m, up to 30 deg apart) in
    # 92 % of the updates; the one at 4.72 m had no static return and moved with the one at 3.57 m (coherence
    # 0.83, 0.24 by chance). On that recording the people estimate was 1 in 0 % of the 891 updates without the
    # rule, in 92 % at 30 deg and in 100 % at 35 deg. One recording, and the angle was chosen on it. 0 turns
    # the rule off. Cost: two still people in one direction count as one.
    still_echo_deg: float = 35.0
    # A still target whose motion repeats like a machine is an object, not a person: the lengths of its cycles
    # vary by at most regular_cv of their median and their heights by at most regular_amp_cv (both: 1.4826 x MAD
    # over the median), over at least regular_min_cycles cycles. Measured 2026-12-16 in 60 s windows: an object at
    # 1.98 m that switched every 3.97 s gave 0.006 to 0.023 and 0.01 to 0.05; the motion of one seated person
    # (20 to 22 per minute) gave 0.02 to 0.11 and 0.05 to 0.6. One object, one person, the limits chosen on them.
    # regular_cv = 0 turns the rule off.
    regular_cv: float = 0.03
    regular_amp_cv: float = 0.06
    regular_min_cycles: int = 5
    regular_window_s: float = 60.0  # the cycles are counted over this long (the still-target window holds too few)
    regular_release: int = 10  # updates with uneven cycles that free a place marked as a machine
    regular_hold_s: float = 120.0  # a mark without a new even-cycle verdict ends after this long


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
    # still: True when a nearer still target is in the same direction (Settings.still_echo_deg). Then this one
    # counts as a second return of that body, and it is shown but not counted as one more person.
    echo: bool = False
    # still, not an echo: the repeat rate of an echo of this body, when the body's own return shows none
    echo_repeat_per_min: float | None = None
    # still: the motion along the line of sight, from the angle of the cell's signal around its fitted circle
    move_mm: float | None = None  # peak to peak in the breathing band
    cycle_cv: float | None = None  # spread of the cycle lengths over their median
    cycle_amp_cv: float | None = None  # spread of the cycle heights over their median
    # still: True when the motion repeats like a machine (Settings.regular_cv). Shown, not counted as a person.
    regular: bool = False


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
    tracks: list[dict] = field(default_factory=list)  # confirmed tracks of moving bodies (tracker.Track.to_json)
    doppler: list[int] | None = None  # per speed bin: summed SNR (dB) of this frame's moving points
    people: int = 0  # confirmed tracks + still targets that no track is near
    radar: dict | None = None  # the radar's own timing of the previous frame and its temperature
    parked: list[dict] = field(default_factory=list)  # places where a track ended inside the view (x, y, since, id)

    def to_json(self) -> dict:
        return asdict(self)


def mark_echoes(stills: list[Target], echo_deg: float) -> None:
    """Mark each still target that has a nearer still target in its direction as an echo of that body.

    A wave that reaches a body by a longer way (off a wall, or twice between the body and a surface) gives a
    second return of the same motion at a greater distance. The nearest return in a direction is the body. A
    body's own return often shows no repeat rate while its echo does, so the body takes the echo's rate along.
    """
    if echo_deg <= 0:
        return
    seen: list[tuple[Target, Target]] = []  # (a nearer target, the body it belongs to)
    for t in sorted(stills, key=lambda q: q.range_m):
        # an echo of an echo is in the echo's direction, so the test is against every nearer target, not only the bodies
        body = next((b for q, b in seen if abs(q.azimuth_deg - t.azimuth_deg) <= echo_deg), None)
        seen.append((t, body if body is not None else t))
        if body is None:
            continue
        t.echo = True
        if body.breath_per_min is None and body.echo_repeat_per_min is None and t.breath_per_min is not None:
            body.echo_repeat_per_min = t.breath_per_min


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


def fit_circle(y: np.ndarray) -> tuple[complex, float, float]:
    """Least-squares circle through complex samples: (centre, radius, spread of the radius over the radius).

    One range cell holds a static part and a part that moves: z = c + a exp(j 4 pi d / wavelength). The
    samples lie on an arc around c. With c removed, the angle is the displacement d.
    """
    x, q = y.real.astype(float), y.imag.astype(float)
    sol, *_ = np.linalg.lstsq(np.column_stack([x, q, np.ones_like(x)]), x * x + q * q, rcond=None)
    cx, cy = sol[0] / 2, sol[1] / 2
    rad = float(np.sqrt(max(sol[2] + cx * cx + cy * cy, 0.0)))
    if rad <= 0:
        return complex(cx, cy), 0.0, float("inf")
    return complex(cx, cy), rad, float(np.std(np.abs(y - (cx + 1j * cy)) - rad) / rad)


def displacement_mm(y: np.ndarray, wavelength_m: float) -> tuple[np.ndarray, float]:
    """Displacement along the line of sight (mm, mean removed) of one cell's complex series, and the circle's spread."""
    c, _rad, spread = fit_circle(y)
    d = np.unwrap(np.angle(y - c)) * wavelength_m / (4 * np.pi) * 1e3
    return d - d.mean(), spread


def moving_part(x: np.ndarray) -> np.ndarray:
    """One complex series from one range bin's antennas (T, A): the weights that keep the most moving power.

    A fixed beam toward the target can sit on a null of the moving part. Measured 2026-12-16 on an object at
    1.98 m: the beam at its reported direction lost the period in 4 of 7 one-minute windows (circle spread 0.4);
    these weights kept it in 7 of 7. The static part stays in the series, as the circle fit needs it.
    The weights do not know the direction: two movers at one range mix.
    """
    d = x - x.mean(axis=0)
    _, vec = np.linalg.eigh(d.conj().T @ d)
    return x @ vec[:, -1].conj()


def _maxima(x: np.ndarray, distance: int) -> np.ndarray:
    """Indices of the local maxima of ``x``, the highest first, none within ``distance`` of a higher one."""
    k = np.flatnonzero((x[1:-1] > x[:-2]) & (x[1:-1] >= x[2:])) + 1
    keep: list[int] = []
    for i in k[np.argsort(x[k])[::-1]]:
        if all(abs(int(i) - j) >= distance for j in keep):
            keep.append(int(i))
    return np.array(sorted(keep), int)


def first_period_rate(x: np.ndarray, fs: float, lo_per_min: float, hi_per_min: float, rel: float = 0.8) -> tuple[float | None, float]:
    """Rate (per minute) and height of the FIRST autocorrelation maximum that reaches ``rel`` of the highest.

    A motion with period T has maxima of about equal height at T, 2T and 3T. The highest is often not the
    first, and the rate then comes out as a half or a third (measured 2026-12-16: 7.0 and 10.5 per minute
    reported for a motion of 21). The first maximum that is nearly as high is T.
    """
    x = x - x.mean()
    n = len(x)
    e = float(np.dot(x, x))
    if e <= 0:
        return None, 0.0
    acf = np.fft.irfft(np.abs(np.fft.rfft(x, 2 * n)) ** 2)[:n] / e
    lo = max(2, int(np.floor(fs * 60 / hi_per_min)))
    hi = min(n // 2, int(np.ceil(fs * 60 / lo_per_min)))
    if hi - lo < 2:
        return None, 0.0
    seg = acf[lo - 1 : hi + 2]
    k = _maxima(seg, 1)
    if not len(k):
        return None, 0.0
    i = int(k[np.argmax(seg[k] >= rel * seg[k].max())])
    a, b, c = float(seg[i - 1]), float(seg[i]), float(seg[i + 1])
    denom = a - 2 * b + c
    lag = lo - 1 + i + (0.5 * (a - c) / denom if denom != 0 else 0.0)
    return float(60.0 * fs / lag), float(b / (1 - lag / n))


def cycle_spread(d: np.ndarray, fs: float, rate_per_min: float) -> tuple[float, float, int] | None:
    """How even the cycles of a repeating displacement are: (cv of their lengths, cv of their heights, cycles).

    Both are 1.4826 x the median absolute deviation over the median, so one odd cycle does not decide.
    The cycle ends are located on the series interpolated 8 times, because one frame is a large part of a cycle.
    """
    f0 = rate_per_min / 60.0
    x = bandpass(d, fs, 0.5 * f0, min(1.6 * f0, 0.45 * fs)).real
    up = 8
    xu = np.fft.irfft(np.fft.rfft(x), up * len(x)) * up
    period = fs * up / f0
    edge = int(0.5 * period)  # the band limit wraps around: the first and the last half cycle are not trusted
    tops = _maxima(xu, int(0.6 * period))
    dips = _maxima(-xu, int(0.6 * period))
    tops = tops[(tops >= edge) & (tops < len(xu) - edge)]
    dips = dips[(dips >= edge) & (dips < len(xu) - edge)]
    if len(tops) < 3 or len(dips) < 2:
        return None
    lengths = np.diff(tops).astype(float)
    heights = np.array([xu[t] - xu[dips[np.argmin(np.abs(dips - t))]] for t in tops])

    def cv(v: np.ndarray) -> float:
        med = float(np.median(v))
        return float(1.4826 * np.median(np.abs(v - med)) / abs(med)) if med else float("inf")

    return cv(lengths), cv(heights), len(lengths)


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
        self.fs = p.frame_rate_hz
        # a moving point is clear of the leakage beside zero speed: 1.5 speed bins, at most point_speed_min
        self.speed_min = min(s.point_speed_min, max(0.19, 1.5 * p.speed_bin_ms))
        self.tracker = Tracker(1.0 / self.fs)
        self.parked: list[dict] = []  # where a track ended inside the view: a person who stopped there
        self.defer_still = False  # True: the caller runs _still_from_window(still_job) and sets still_result
        self.still_job: np.ndarray | None = None
        self.still_result: tuple[list[Target], np.ndarray, dict | None] | None = None
        self._last_stills: list[Target] = []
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
        self.Wbuf = max(self.W, int(round(s.regular_window_s * self.fs)) if s.regular_cv > 0 else 0)
        self.buf = np.zeros((self.Wbuf, R, 8), np.complex64)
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
        # places marked as a machine: (verdicts against the mark, seconds since the last verdict for it)
        self._regular: dict[tuple[int, int], tuple[int, float]] = {}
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
        if self.n < self.Wbuf:
            w = self.buf[: self.n]
        else:
            i = self.n % self.Wbuf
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
        still_ok = self.profile.still_capable and frame.azimuth is not None
        if self.first_fno is None:
            self.first_fno = frame.frame_number
        lost = frame.frame_number - self.first_fno - self.n

        consecutive = self.prev_fno is not None and frame.frame_number == self.prev_fno + 1
        if still_ok:
            z = frame.azimuth[self.r0 : self.r1]
            if consecutive and self.prev is not None:
                p = np.abs(self._beamform(z - self.prev)) ** 2
                self.activity = (s.activity_ema * p + (1 - s.activity_ema) * self.activity).astype(np.float32)
            self.prev = z
            self.buf[self.n % self.Wbuf] = z
        self.prev_fno = frame.frame_number
        self.n += 1

        # movers, from the demo's points
        pts = frame.points
        keep, moving = moving_points(pts, self.speed_min, s.r_min_m, s.leak_range_m)
        self.recent.append(pts[moving])
        side = frame.side if len(frame.side) == len(pts) else np.zeros((len(pts), 2), np.float32)
        tracks = [t.to_json() for t in self.tracker.push(pts[moving], side[moving, 0])] if self.classify else []
        nd, dv = self.profile.n_doppler, self.profile.speed_bin_ms
        spec = np.zeros(nd)
        if moving.any():
            k = np.clip(np.round(pts[moving, 3] / dv).astype(int) + nd // 2, 0, nd - 1)
            np.add.at(spec, k, 10 ** (side[moving, 0] / 10))
        doppler = np.round(10 * np.log10(np.maximum(spec, 1.0))).astype(int).tolist()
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
        if frame.range_doppler is not None:
            rd = frame.range_doppler[self.r0 : self.r1]
            maps = {"range_doppler": np.clip(np.round(rd - np.median(rd)), 0, 60).astype(int).tolist()}
        if self.n % self.every == 0 and consecutive and still_ok:
            act_db = self._db_over_median(self.activity)
            # range_*: the strongest direction per range bin, for the range-over-time picture
            maps = {**(maps or {}), "activity": self._grid(act_db),
                    "range_activity": np.clip(np.round(act_db.max(axis=1)), 0, 60).astype(int).tolist()}
            self._stills = []
            if self.classify and ready and quiet >= max(self.min_frames, int(s.quiet_s * self.fs)):
                if self.defer_still:
                    # the engine computes it off the frame path (it takes tens of ms) and hands it back
                    self.still_job = self._window(min(quiet, self.Wbuf)).copy()
                    result, self.still_result = self.still_result, None
                else:
                    result = self._still_from_window(self._window(min(quiet, self.Wbuf)))
                if result is not None:
                    self._stills, micro_db, breath = result
                    maps["micro"] = self._grid(micro_db)
                    maps["range_micro"] = np.clip(np.round(micro_db.max(axis=1)), 0, 60).astype(int).tolist()
                elif self.defer_still:
                    self._stills = self._last_stills  # no new result yet: the last decision stands
            self._last_stills = self._stills
            # dwell: a place keeps its seconds only while a still target is there at every update
            dwell: dict[tuple[int, int], float] = {}
            for t in self._stills:
                key = (int(round(t.range_m / 0.3)), int(round(t.azimuth_deg / 15)))
                dwell[key] = self._dwell.get(key, 0.0) + self.every / self.fs
                t.dwell_s = round(dwell[key], 1)
            self._dwell = dwell
        if movers:
            # The still-target window restarts at every motion, also at a small one of a seated person. The
            # places that held a still target stay as parked places, so that person does not vanish for the
            # 12 s the window needs. A track that starts there (the person walks away) removes the place.
            for t in self._stills:
                if t.echo or t.regular:
                    continue  # an echo or a machine is not a place where a body is
                if all(np.hypot(t.x - p["x"], t.y - p["y"]) > 1.0 for p in self.parked):
                    self.parked.append({"x": t.x, "y": t.y, "since": frame.t_host, "id": 0})
            self._stills, self._last_stills, self.still_result = [], [], None  # a result from before the mover is stale
        stills = self._stills

        if not self.classify:
            scene = "scan"
        elif movers:
            scene = "moving"
        elif any(t.breath_per_min is not None and not t.regular for t in stills):
            scene = "still_breathing"
        elif any(not t.regular for t in stills):
            scene = "still_presence"
        else:
            scene = "empty"
        self.scene, self.targets = scene, movers + stills

        points = np.round(np.column_stack([pts[keep], side[keep, 0], moving[keep]]), 2).tolist() if keep.any() else []
        # A track that ends inside the view is a person who stopped. Keep the place ("parked") until a
        # track starts near it, a still target takes over, or parked_s passes: the count must not drop
        # to zero in the seconds between "stopped walking" and "seen as a still target".
        for t in self.tracker.ended:
            r, az = float(np.hypot(t.x[0], t.x[1])), abs(float(np.degrees(np.arctan2(t.x[0], t.x[1]))))
            if 0.7 <= r <= s.r_max_m - 0.3 and az <= 50:
                self.parked.append({"x": round(float(t.x[0]), 2), "y": round(float(t.x[1]), 2), "since": frame.t_host, "id": t.id})
        real = [k for k in tracks if not k["shadow"]]
        near = lambda p, q, d: np.hypot(p["x"] - q["x"], p["y"] - q["y"]) <= d  # noqa: E731
        self.parked = [p for p in self.parked if frame.t_host - p["since"] <= s.parked_s
                       and not any(near(p, k, 1.0) for k in real)
                       and not any(np.hypot(p["x"] - t.x, p["y"] - t.y) <= 1.0 for t in stills)
                       # the two stages measure direction in different ways and disagreed by 45 deg on one evening,
                       # so a still target at the same distance (0.5 m) also takes a parked place over
                       and not any(abs(float(np.hypot(p["x"], p["y"])) - t.range_m) <= 0.5 for t in stills)]
        # A still target within 0.8 m of a track is that person, not one more. One beyond 50 deg is at the edge
        # of the antenna's view, where the 8-antenna beam is widest: shown, not counted.
        # An echo is a second return of a body that is already counted.
        apart = [t for t in stills if not t.echo and not t.regular and abs(t.azimuth_deg) <= 50
                 and all(np.hypot(t.x - k["x"], t.y - k["y"]) > 0.8 for k in real)]
        people = len(real) + len(apart) + len(self.parked) if self.classify else 0
        if movers and not real:
            people = max(people, 1)
        if scene == "empty" and self.classify and (real or self.parked):
            # a track that still coasts is a mover; a parked place is somebody who walked there and did not walk away
            self.scene = scene = "moving" if real else "still_presence"
        radar = None
        if frame.stats is not None:
            proc_us, uart_us, margin_us = frame.stats
            radar = {"processing_ms": round(proc_us / 1e3, 1), "uart_ms": round(uart_us / 1e3, 1),
                     "slack_ms": round((margin_us - uart_us) / 1e3, 1), "temp_c": frame.temp_c}
        return State(frame.t_host, frame.frame_number, lost, scene, ready, self.targets, points, maps, breath,
                     tracks, doppler, people, radar, [dict(p) for p in self.parked])

    def _still_from_window(self, zw: np.ndarray) -> tuple[list[Target], np.ndarray, dict | None]:
        """Still targets in ``zw``: the heatmaps since the last mover, (frames, range, antenna).

        Reads no state that ``push`` writes, so the engine can run it in a worker thread.
        """
        s = self.settings
        zl, zw = zw, zw[-self.W :]  # the long window is for the cycle count only; everything else keeps window_s
        b = bandpass(self._beamform(zw - zw.mean(axis=0)), self.fs, s.band_lo_hz, s.band_hi_hz)  # (T, R, A)
        micro_db = self._db_over_median((np.abs(b) ** 2).sum(axis=0))
        out: list[Target] = []
        breath = None
        repeating: set[tuple[int, int]] = set()
        # a mark ages with every update and ends regular_hold_s after the last even-cycle verdict, or at regular_release
        step = self.every / self.fs
        regular: dict[tuple[int, int], tuple[int, float]] = {
            k: (m, age + step) for k, (m, age) in self._regular.items() if m < s.regular_release and age + step <= s.regular_hold_s}
        for ri, ai, db in self._peaks(micro_db, s.micro_db):
            r, sin = float(self.ranges[ri]), float(self.sin_az[ai])
            t = Target("still", round(r, 2), round(float(self.az_deg[ai]), 1), round(r * sin, 2),
                       round(r * float(np.sqrt(max(0.0, 1 - sin * sin))), 2), None, round(db, 1))
            y = b[:, ri, ai]
            rate, qual = acf_rate(y, self.fs, s.rate_min_per_min, s.rate_max_per_min)
            key = (int(round(t.range_m / 0.3)), int(round(t.azimuth_deg / 15)))
            limit = s.acf_release if key in self._repeating else s.acf_min
            # the same cell without the band limit: its angle around the fitted circle is the displacement
            steer = np.exp(-2j * np.pi * np.arange(zw.shape[2]) * (ai - s.n_angle // 2) / s.n_angle)
            disp, spread = displacement_mm(zw[:, ri, :] @ steer, self.profile.wavelength_m)
            d_rate, d_qual = (None, 0.0)
            if spread <= 0.5:
                slow = bandpass(disp, self.fs, s.band_lo_hz, s.band_hi_hz).real
                t.move_mm = round(float(np.ptp(slow)), 2)
                d_rate, d_qual = first_period_rate(slow, self.fs, s.rate_min_per_min, s.rate_max_per_min)
            if rate is not None and qual >= limit:
                t.breath_per_min, t.breath_quality = round(rate, 1), round(qual, 2)
                repeating.add(key)
            elif d_rate is not None and d_qual >= limit:
                # A body's own return often turns less than a full circle and shares its cell with static parts:
                # the complex signal then shows no period, and its angle does.
                t.breath_per_min, t.breath_quality = round(d_rate, 1), round(d_qual, 2)
                repeating.add(key)
            if s.regular_cv > 0:
                long_d, long_spread = displacement_mm(moving_part(zl[:, ri, :]), self.profile.wavelength_m)
                l_rate, l_qual = first_period_rate(bandpass(long_d, self.fs, s.band_lo_hz, s.band_hi_hz).real, self.fs,
                                                   s.rate_min_per_min, s.rate_max_per_min)
                usable = l_rate is not None and l_qual >= s.acf_release and long_spread <= 0.5
                cyc = cycle_spread(long_d, self.fs, l_rate) if usable else None
                verdict = None  # None: too few cycles to say
                if cyc is not None and cyc[2] >= s.regular_min_cycles:
                    t.cycle_cv, t.cycle_amp_cv = round(cyc[0], 3), round(cyc[1], 3)
                    verdict = cyc[0] <= s.regular_cv and cyc[1] <= s.regular_amp_cv
                # A place that was a machine stays one while nothing says otherwise: the window restarts at every
                # mover, and a machine does not leave. regular_release verdicts against it in a row free the place.
                if verdict:
                    regular[key] = (0, 0.0)
                elif key in regular and verdict is False:
                    regular[key] = (regular[key][0] + 1, regular[key][1])
                t.regular = key in regular and regular[key][0] < s.regular_release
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
        self._regular = regular
        # an object that repeats like a machine is no body: a person behind it must not become its echo
        mark_echoes([t for t in out if not t.regular], s.still_echo_deg)
        return out, micro_db, breath
