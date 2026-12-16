"""Turn a request in physical terms into the CLI lines of the out-of-box demo.

A client says what it needs (how far, how fast, how often, which outputs). ``design`` picks
the chirp, and ``profile.parse_profile`` then checks the result against the device and the
frame-time budget. Fixed here: 3 TX in time division (8 azimuth and 4 elevation virtual
antennas), a 24 us ramp that starts at 60 GHz, a 20.48 us sample window.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass

from .profile import C, Profile, ProfileError, parse_profile

RAMP_US = 24.0
ADC_START_US = 3.0
WINDOW_US = 20.48  # the sampled part of the ramp; 3.4 GHz at the full slope
MIN_IDLE_US = 7.0  # the value of every TI profile for this device
FULL_SLOPE = 166.0  # MHz/us: 3.98 GHz over the ramp, 4.4 cm range bins
N_TX = 3


@dataclass(frozen=True)
class Spec:
    """What a client asks for. Every field has a default, so ``{}`` is a valid request."""

    max_range_m: float = 4.5  # farthest distance of interest
    range_resolution_m: float = 0.044  # 0.044 is the finest this device gives
    max_speed_ms: float = 4.0  # fastest radial speed measured without ambiguity
    speed_resolution_ms: float = 0.13
    frame_rate_hz: float = 8.0
    points: bool = True
    azimuth_heatmap: bool = True  # needed for still people and for the room image
    range_doppler_heatmap: bool = False
    range_profile: bool = False
    clutter_removal: str = "host"  # "host": keep static returns; "firmware": movers only
    cfar_db: float = 15.0  # detection threshold; lower gives more points and more noise
    second_peak: float = 0.5  # report a second direction per range bin from this share of the first

    def problems(self) -> list[str]:
        out = []
        lim = {"max_range_m": (0.5, 20), "range_resolution_m": (0.04, 0.5), "max_speed_ms": (0.5, 13),
               "speed_resolution_ms": (0.02, 2), "frame_rate_hz": (0.5, 30), "cfar_db": (3, 30), "second_peak": (0.05, 1)}
        for k, (lo, hi) in lim.items():
            if not lo <= getattr(self, k) <= hi:
                out.append(f"{k} must be between {lo} and {hi}")
        if self.clutter_removal not in ("host", "firmware"):
            out.append('clutter_removal must be "host" or "firmware"')
        if not (self.points or self.azimuth_heatmap or self.range_doppler_heatmap or self.range_profile):
            out.append("at least one output must be on")
        return out


def design(spec: Spec) -> tuple[Profile, list[str]]:
    """The profile for ``spec`` and the notes on what was rounded. Raises ``ProfileError``."""
    if p := spec.problems():
        raise ProfileError("; ".join(p))
    notes = []
    # range: the bandwidth sets the bin; the bin count sets the reach (80 % of it is usable)
    slope = min(FULL_SLOPE, C / (2 * spec.range_resolution_m * WINDOW_US * 1e-6) / 1e12)
    slope = round(slope, 1)
    bin_m = C / (2 * slope * 1e12 * WINDOW_US * 1e-6)
    n_adc = next((n for n in (64, 128, 256, 512) if 0.8 * n * bin_m >= spec.max_range_m), 0)
    if not n_adc or n_adc / WINDOW_US * 1e3 > 12500:
        raise ProfileError(f"{spec.max_range_m} m at {bin_m * 100:.1f} cm bins needs more than 256 range bins; "
                           f"ask for a range resolution of {spec.max_range_m / (0.8 * 256):.3f} m or coarser")
    fs_ksps = round(n_adc / WINDOW_US * 1e3)
    if abs(bin_m - spec.range_resolution_m) > 0.002:
        notes.append(f"range bin is {bin_m * 100:.1f} cm (the device limit is 4.4 cm)")
    # speed: the chirp period sets the highest speed, the loop count sets the bin
    lam = C / (60e9 + slope * 1e12 * (ADC_START_US + WINDOW_US / 2) * 1e-6)
    idle = max(MIN_IDLE_US, round(lam / (4 * spec.max_speed_ms) / N_TX * 1e6 - RAMP_US))
    v_max = lam / (4 * N_TX * (idle + RAMP_US) * 1e-6)
    loops = min(128, max(16, 1 << round(math.log2(max(1.0, 2 * v_max / spec.speed_resolution_ms)))))
    if abs(v_max - spec.max_speed_ms) > 0.05 * spec.max_speed_ms:
        notes.append(f"highest speed is {v_max:.1f} m/s (the shortest chirp period of this design)")
    v_bin = 2 * v_max / loops
    if abs(v_bin - spec.speed_resolution_ms) > 0.1 * spec.speed_resolution_ms:
        notes.append(f"speed bin is {v_bin:.2f} m/s (the loop count is a power of 2 between 16 and 128)")
    period_ms = round(1000.0 / spec.frame_rate_hz, 2)
    pts = 1 if spec.points else 0
    cfar = f"{spec.cfar_db:.1f}"
    lines = [
        "sensorStop", "flushCfg", "dfeDataOutputMode 1", "channelCfg 15 7 0", "adcCfg 2 1", "adcbufCfg -1 0 1 1 1", "lowPower 0 0",
        f"profileCfg 0 60 {idle:g} {ADC_START_US:g} {RAMP_US:g} 0 0 {slope:g} 1 {n_adc} {fs_ksps} 0 0 158",
        "chirpCfg 0 0 0 0 0 0 0 1", "chirpCfg 1 1 0 0 0 0 0 4", "chirpCfg 2 2 0 0 0 0 0 2",
        f"frameCfg 0 2 {loops} 0 {period_ms:g} 1 0",
        f"guiMonitor -1 {pts} {int(spec.range_profile)} 0 {int(spec.azimuth_heatmap)} {int(spec.range_doppler_heatmap)} 1",
        f"cfarCfg -1 0 2 8 4 3 0 {cfar} 0", f"cfarCfg -1 1 0 4 2 3 1 {cfar} 0",
        f"multiObjBeamForming -1 1 {spec.second_peak:g}", "calibDcRangeSig -1 0 -5 8 256",
        f"clutterRemoval -1 {int(spec.clutter_removal == 'firmware')}",
        "compRangeBiasAndRxChanPhase 0.0 1 0 1 0 1 0 1 0 1 0 1 0 1 0 1 0 1 0 1 0 1 0 1 0",
        "measureRangeBiasAndRxChanPhase 0 1. 0.2", "aoaFovCfg -1 -90 90 -90 90",
        f"cfarFovCfg -1 0 0.25 {min(spec.max_range_m * 1.25, n_adc * bin_m):.2f}", f"cfarFovCfg -1 1 -{v_max:.2f} {v_max:.2f}",
        "extendedMaxVelocity -1 0", "CQRxSatMonitor 0 3 4 63 0", "CQSigImgMonitor 0 127 4", "analogMonitor 0 0",
        "lvdsStreamCfg -1 0 0 0", "bpmCfg -1 0 0 0", "calibData 0 0 0", "sensorStart",
    ]
    profile = parse_profile("\n".join(lines))
    if spec.azimuth_heatmap and spec.clutter_removal == "firmware":
        notes.append("with firmware clutter removal the azimuth heatmap is all zeros: no still people, no room image")
    return profile, notes


def spec_from(data: dict) -> Spec:
    known = set(asdict(Spec()))
    if extra := set(data) - known:
        raise ProfileError(f"unknown fields: {sorted(extra)}; known: {sorted(known)}")
    try:
        return Spec(**data)
    except TypeError as e:
        raise ProfileError(str(e)) from None
