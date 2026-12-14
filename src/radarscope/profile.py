"""Radar profile: the CLI lines sent to the out-of-box demo and the numbers derived from them."""

from __future__ import annotations

from dataclasses import dataclass
from importlib import resources
from pathlib import Path

C = 299_792_458.0
UART_BYTES_PER_S = 921_600 / 10  # 8N1
MIN_PERIOD_MS = 33.0  # a 20 ms period halted the firmware (bring-up study, 2026-12-14)
MAX_UART_DUTY = 0.8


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

    @property
    def text(self) -> str:
        return "\n".join(self.lines) + "\n"

    @property
    def frame_rate_hz(self) -> float:
        return 1.0 / self.frame_period_s


def _one(lines: list[list[str]], name: str) -> list[str]:
    found = [t for t in lines if t[0] == name]
    if len(found) != 1:
        raise ProfileError(f"profile needs exactly one {name} line, found {len(found)}")
    return found[0]


def parse_profile(text: str) -> Profile:
    lines = tuple(s.strip() for s in text.splitlines() if s.strip() and not s.strip().startswith("%"))
    tok = [s.split() for s in lines]
    prof = _one(tok, "profileCfg")
    frame = _one(tok, "frameCfg")
    gui = _one(tok, "guiMonitor")
    clutter = _one(tok, "clutterRemoval")
    start_ghz, slope_mhz_us = float(prof[2]), float(prof[8])
    n_adc, fs_ksps = int(prof[10]), float(prof[11])
    period_ms = float(frame[5])
    azimuth = gui[5] == "1"
    range_doppler = gui[6] == "1"
    n_bins = 1 << (n_adc - 1).bit_length()
    range_bin = C * fs_ksps * 1e3 / (2 * slope_mhz_us * 1e12 * n_bins)

    if period_ms < MIN_PERIOD_MS:
        raise ProfileError(f"frame period {period_ms} ms is below {MIN_PERIOD_MS} ms; 20 ms halted the firmware")
    n_doppler = int(frame[3])
    est_bytes = 1800 + (n_bins * 8 * 4 + 8 if azimuth else 0) + (n_bins * n_doppler * 2 + 8 if range_doppler else 0)
    duty = est_bytes / UART_BYTES_PER_S / (period_ms / 1e3)
    if duty > MAX_UART_DUTY:
        raise ProfileError(
            f"about {est_bytes} B/frame needs {duty:.0%} of the {period_ms} ms period on the UART (limit {MAX_UART_DUTY:.0%})"
        )
    return Profile(
        lines=lines,
        n_range_bins=n_bins,
        range_bin_m=range_bin,
        frame_period_s=period_ms / 1e3,
        wavelength_m=C / (start_ghz * 1e9),
        azimuth_heatmap=azimuth,
        clutter_removal=clutter[2] == "1",
    )


PACKAGED = {
    "presence_5hz": "Presence: classify movers and still people (CFAR 15 dB)",
    "room_scan": "Room scan: more static points for the room model (CFAR 6 dB), no classification",
}
CLASSIFYING = {"presence_5hz"}


def load_profile(path: Path | None, name: str = "presence_5hz") -> Profile:
    if path is None:
        text = resources.files("radarscope").joinpath(f"profiles/{name}.cfg").read_text()
    else:
        text = path.read_text()
    return parse_profile(text)


def packaged_profiles() -> dict[str, Profile]:
    return {name: load_profile(None, name) for name in PACKAGED}
