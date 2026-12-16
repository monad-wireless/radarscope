"""Radar profile: the CLI lines sent to the out-of-box demo and the numbers derived from them.

One frame must fit its period. The demo asserts, and stays halted until the reset switch is
pressed, when the next frame starts while the current one is still in work (mmWave SDK user
guide, ``frameCfg``). One frame is chirps + processing on the radar + UART output:

    2026-12-14  20 ms period, 19.5 ms of UART output                     halted
    2026-12-14  62.5 ms period, 19 ms chirps + 7 ms processing + 46 ms UART   halted

``parse_profile`` refuses a profile whose estimate passes ``MAX_FRAME_LOAD`` of the period.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

C = 299_792_458.0
UART_BYTES_PER_S = 921_600 / 10  # 8N1
MIN_PERIOD_MS = 33.0  # nothing shorter was ever run with success
MAX_FRAME_LOAD = 0.9
MAX_CHIRP_DUTY = 0.5  # SDK user guide: active chirp time <= 50 % of the frame period
POINTS_BUDGET = 150  # points per frame the UART estimate leaves room for (the most seen in one frame: 51)
L3_BYTES = 768 * 1024  # IWR6843 datasheet: radar data cube RAM


class ProfileError(ValueError):
    pass


@dataclass(frozen=True)
class Profile:
    lines: tuple[str, ...]
    n_range_bins: int
    range_bin_m: float
    frame_period_s: float
    wavelength_m: float
    azimuth_heatmap: bool
    clutter_removal: bool
    n_doppler: int = 32
    speed_bin_ms: float = 0.81
    chirps_ms: float = 3.0  # active chirp time per frame
    processing_ms: float = 7.0  # estimate of the radar's own processing
    uart_ms: float = 0.0  # estimate of the UART output time
    range_doppler: bool = False
    points: bool = True
    cube_bytes: int = 0

    @property
    def text(self) -> str:
        return "\n".join(self.lines) + "\n"

    @property
    def frame_rate_hz(self) -> float:
        return 1.0 / self.frame_period_s

    @property
    def config_id(self) -> str:
        """Short content hash: two profiles with the same commands have the same id."""
        return hashlib.sha256(self.text.encode()).hexdigest()[:12]

    @property
    def still_capable(self) -> bool:
        """Still targets need the zero-Doppler heatmap, which firmware clutter removal empties."""
        return self.azimuth_heatmap and not self.clutter_removal

    def derived(self) -> dict:
        v_max = self.speed_bin_ms * self.n_doppler / 2
        load = self.chirps_ms + self.processing_ms + self.uart_ms
        return {
            "config_id": self.config_id,
            "range_bin_m": round(self.range_bin_m, 4),
            "range_bins": self.n_range_bins,
            "max_range_m": round(self.range_bin_m * self.n_range_bins, 2),
            "usable_range_m": round(0.8 * self.range_bin_m * self.n_range_bins, 2),
            "speed_bin_ms": round(self.speed_bin_ms, 4),
            "speed_bins": self.n_doppler,
            "max_speed_ms": round(v_max, 2),
            "frame_period_ms": round(self.frame_period_s * 1e3, 2),
            "frame_rate_hz": round(self.frame_rate_hz, 2),
            "outputs": {"points": self.points, "azimuth_heatmap": self.azimuth_heatmap, "range_doppler_heatmap": self.range_doppler},
            "clutter_removal": "firmware" if self.clutter_removal else "host",
            "labels": {"movers": self.points, "tracks": self.points, "still_targets": self.still_capable, "doppler": self.points},
            # where one frame's time goes on the radar; the sum is the age of a frame when its last byte arrives
            "budget_ms": {"chirps": round(self.chirps_ms, 1), "processing": round(self.processing_ms, 1),
                          "uart": round(self.uart_ms, 1), "total": round(load, 1),
                          "load": round(load / (self.frame_period_s * 1e3), 2)},
            "radar_cube_kb": round(self.cube_bytes / 1024),
        }


def _one(lines: list[list[str]], name: str) -> list[str]:
    found = [t for t in lines if t[0] == name]
    if len(found) != 1:
        raise ProfileError(f"profile needs exactly one {name} line, found {len(found)}")
    return found[0]


def parse_profile(text: str, enforce: bool = True) -> Profile:
    """``enforce=False`` reads the numbers of a profile that is only replayed, never sent to the radar."""
    lines = tuple(s.strip() for s in text.splitlines() if s.strip() and not s.strip().startswith("%"))
    tok = [s.split() for s in lines]
    try:
        prof, frame, gui, clutter = (_one(tok, n) for n in ("profileCfg", "frameCfg", "guiMonitor", "clutterRemoval"))
        start_ghz, idle_us, adc_start_us, ramp_us, slope_mhz_us = (float(prof[i]) for i in (2, 3, 4, 5, 8))
        n_adc, fs_ksps = int(prof[10]), float(prof[11])
        n_tx = int(frame[2]) - int(frame[1]) + 1
        loops, period_ms = int(frame[3]), float(frame[5])
        g_points, g_range, g_noise, g_az, g_rd = (gui[i] for i in (2, 3, 4, 5, 6))
        clutter_on = clutter[2] == "1"
    except (IndexError, ValueError) as e:
        raise ProfileError(f"a profile line is malformed: {e}") from None
    if any(t[0] in ("advFrameCfg", "subFrameCfg") for t in tok) or _one(tok, "dfeDataOutputMode")[1] != "1":
        raise ProfileError("advanced frames (sub-frames) are not supported by this service")
    n_bins = 1 << (n_adc - 1).bit_length()
    n_doppler = max(16, 1 << (loops - 1).bit_length())
    slope = slope_mhz_us * 1e12
    range_bin = C * fs_ksps * 1e3 / (2 * slope * n_bins)
    # carrier at the centre of the sampled part of the ramp
    lam = C / (start_ghz * 1e9 + slope * (adc_start_us * 1e-6 + n_adc / (fs_ksps * 1e3) / 2))
    chirp_period_s = n_tx * (idle_us + ramp_us) * 1e-6
    speed_bin = lam / (2 * n_doppler * chirp_period_s)
    chirps_ms = loops * chirp_period_s * 1e3

    problems = []
    if period_ms < MIN_PERIOD_MS:
        problems.append(f"frame period {period_ms} ms is below {MIN_PERIOD_MS} ms")
    if loops < 4 or loops % 4:
        problems.append(f"{loops} chirp loops: the demo needs a multiple of 4")
    if adc_start_us + n_adc / fs_ksps * 1e3 > ramp_us:
        problems.append("the ADC samples do not fit in the ramp")
    if start_ghz < 60 or start_ghz + slope_mhz_us * ramp_us / 1e3 > 64.0:
        problems.append("the ramp leaves the 60 to 64 GHz band")
    if fs_ksps > 12500 or slope_mhz_us > 250:
        problems.append("above the device limit (12.5 Msps complex, 250 MHz/us)")
    cube = n_bins * loops * n_tx * 4 * 4 + n_bins * n_doppler * 2  # radar cube + detection matrix, 4 RX
    if cube > L3_BYTES:
        problems.append(f"the radar cube needs {cube // 1024} kB, the device has {L3_BYTES // 1024} kB")
    if chirps_ms > MAX_CHIRP_DUTY * period_ms:
        problems.append(f"chirps take {chirps_ms:.1f} ms, more than half of the {period_ms} ms period")
    nbytes = 40 + 8 + 24 + 8 + 28  # header, stats, temperature
    nbytes += POINTS_BUDGET * (20 if g_points == "1" else 16) + 16 if g_points != "0" else 0
    nbytes += (n_bins * 2 + 8) * ((g_range == "1") + (g_noise == "1"))
    nbytes += (n_bins * 8 * 4 + 8 if g_az == "1" else 0) + (n_bins * n_doppler * 2 + 8 if g_rd == "1" else 0)
    uart_ms = nbytes / UART_BYTES_PER_S * 1e3
    processing_ms = 3.0 + 4.0 * n_bins * loops * n_tx / (128 * 64 * 3)  # measured: 6.7 ms at 128 x 64 x 3
    load = chirps_ms + processing_ms + uart_ms
    if load > MAX_FRAME_LOAD * period_ms:
        problems.append(f"one frame needs about {load:.0f} ms (chirps {chirps_ms:.0f}, processing {processing_ms:.0f}, "
                        f"UART {uart_ms:.0f}) of a {period_ms:g} ms period. The limit is {MAX_FRAME_LOAD:.0%}. "
                        "A frame that does not fit halts the radar until its reset switch is pressed")
    if problems and enforce:
        raise ProfileError("; ".join(problems))
    return Profile(
        lines=lines, n_range_bins=n_bins, range_bin_m=range_bin, frame_period_s=period_ms / 1e3, wavelength_m=lam,
        azimuth_heatmap=g_az == "1", clutter_removal=clutter_on, n_doppler=n_doppler, speed_bin_ms=speed_bin,
        chirps_ms=chirps_ms, processing_ms=processing_ms, uart_ms=uart_ms, range_doppler=g_rd == "1",
        points=g_points != "0", cube_bytes=cube,
    )


PACKAGED = {
    "presence_8hz": "Presence, fine speed: movers, tracks, still people (8 frames/s, 0.13 m/s speed step, 5.6 m)",
    "presence_5hz": "Presence, long range: the first profile (5 frames/s, 0.81 m/s speed step, 11 m)",
    "room_scan": "Room scan: more static points for the room model (CFAR 6 dB), no classification",
    "doppler_3hz": "Range-Doppler map: movers only, firmware clutter removal (3.3 frames/s)",
    "low_latency": "Low latency: moving points only, 18 frames/s, no still people",
}
DEFAULT = "presence_8hz"
CLASSIFYING = {"presence_8hz", "presence_5hz", "doppler_3hz", "low_latency"}


def load_profile(path: Path | None, name: str = DEFAULT) -> Profile:
    if path is None:
        text = resources.files("radarscope").joinpath(f"profiles/{name}.cfg").read_text()
    else:
        text = path.read_text()
    return parse_profile(text)


def packaged_profiles() -> dict[str, Profile]:
    return {name: load_profile(None, name) for name in PACKAGED}
