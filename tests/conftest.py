"""Synthetic out-of-box demo packets. No test opens a serial port or a socket to a radar."""

from __future__ import annotations

import struct

import numpy as np
import pytest

from radarscope.profile import Profile, load_profile
from radarscope.protocol import HEADER, MAGIC, TLV_AZIMUTH_HEATMAP, TLV_POINTS, TLV_SIDE_INFO


def make_packet(frame_number: int, points: np.ndarray | None = None, azimuth: np.ndarray | None = None) -> bytes:
    """One packet. ``points`` (n, 4) float; ``azimuth`` complex (range bins, 8)."""
    points = np.zeros((0, 4), np.float32) if points is None else np.asarray(points, np.float32)
    tlvs = [
        (TLV_POINTS, points.astype("<f4").tobytes()),
        (TLV_SIDE_INFO, np.full((len(points), 2), 150, "<i2").tobytes()),
    ]
    if azimuth is not None:
        iq = np.empty(azimuth.size * 2, "<i2")
        iq[0::2] = np.round(azimuth.imag.ravel())
        iq[1::2] = np.round(azimuth.real.ravel())
        tlvs.append((TLV_AZIMUTH_HEATMAP, iq.tobytes()))
    body = b"".join(struct.pack("<2I", t, len(b)) + b for t, b in tlvs)
    total = HEADER.size + len(body)
    return HEADER.pack(MAGIC, 0x03050004, total, 0xA6843, frame_number, 0, len(points), len(tlvs), 0) + body


@pytest.fixture(scope="session")
def profile() -> Profile:
    return load_profile(None, "presence_5hz")  # the first profile: 256 range bins, 5 frames/s


def scene(profile: Profile, n_frames: int, breath_hz: float | None, rng: np.random.Generator,
          breath_bin: int = 50, excursion_rad: float = 2.0) -> list[np.ndarray]:
    """Azimuth heatmaps of a static room, with one breathing reflector on boresight if asked."""
    static = (rng.normal(size=(profile.n_range_bins, 8)) + 1j * rng.normal(size=(profile.n_range_bins, 8))) * 200
    out = []
    for i in range(n_frames):
        z = static + (rng.normal(size=static.shape) + 1j * rng.normal(size=static.shape)) * 3
        if breath_hz is not None:
            phase = excursion_rad * np.sin(2 * np.pi * breath_hz * i * profile.frame_period_s)
            z[breath_bin] += 400 * np.exp(1j * phase)  # same phase on all 8 antennas: azimuth 0
        out.append(z)
    return out
