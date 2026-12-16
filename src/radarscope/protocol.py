"""Out-of-box demo UART packet (mmWave SDK 3.x) and the record framing radarscope stores.

Packet: 40-byte header (magic[8], version, totalPacketLen, platform, frameNumber,
timeCpuCycles, numDetectedObj, numTLVs, subFrameNumber, all u32 LE), then numTLVs
records of (type u32, length u32, payload). A record on disk or on the reader pipe is
``<f8 host_unix_time><u4 nbytes>`` followed by the raw packet.
"""

from __future__ import annotations

import struct
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import numpy as np

MAGIC = bytes([2, 1, 4, 3, 6, 5, 8, 7])
HEADER = struct.Struct("<8s8I")
RECORD = struct.Struct("<dI")

TLV_POINTS = 1
TLV_AZIMUTH_HEATMAP = 4
TLV_RANGE_DOPPLER = 5
TLV_STATS = 6
TLV_SIDE_INFO = 7
TLV_TEMPERATURE = 9

_EMPTY_POINTS = np.zeros((0, 4), np.float32)
_EMPTY_SIDE = np.zeros((0, 2), np.float32)


class PacketError(ValueError):
    pass


@dataclass
class Frame:
    t_host: float
    frame_number: int
    n_points: int
    points: np.ndarray  # (n, 4) x, y, z in m, radial speed in m/s
    side: np.ndarray  # (n, 2) snr, noise in dB
    azimuth: np.ndarray | None  # complex64 (range bins, 8 virtual antennas), zero Doppler
    range_doppler: np.ndarray | None = None  # float32 dB (range bins, speed bins), zero speed in the centre column
    # stats TLV, microseconds: processing between frames, UART output, margin (which excludes the UART time)
    stats: tuple[int, int, int] | None = None
    temp_c: int | None = None  # hottest of the radar's ten temperature sensors


_Q9_DB = 20 * np.log10(2) / 512.0  # the demo sends log2 magnitudes in Q9


def parse_packet(t_host: float, pkt: bytes, n_range_bins: int) -> Frame:
    if len(pkt) < HEADER.size:
        raise PacketError(f"packet of {len(pkt)} B is shorter than the header")
    magic, _ver, total, _plat, fno, _cyc, nobj, ntlv, _sub = HEADER.unpack_from(pkt, 0)
    if magic != MAGIC or total != len(pkt):
        raise PacketError(f"bad magic or length (header says {total}, got {len(pkt)})")
    frame = Frame(t_host, fno, nobj, _EMPTY_POINTS, _EMPTY_SIDE, None)
    p = HEADER.size
    for _ in range(ntlv):
        if p + 8 > total:
            raise PacketError("TLV header runs past the packet")
        typ, ln = struct.unpack_from("<2I", pkt, p)
        p += 8
        if p + ln > total:
            raise PacketError(f"TLV {typ} of {ln} B runs past the packet")
        body = pkt[p : p + ln]
        p += ln
        if typ == TLV_POINTS:
            if ln != nobj * 16:
                raise PacketError(f"points TLV is {ln} B for {nobj} objects")
            frame.points = np.frombuffer(body, "<f4").reshape(-1, 4)
        elif typ == TLV_SIDE_INFO:
            frame.side = np.frombuffer(body, "<i2").reshape(-1, 2).astype(np.float32) / 10.0
        elif typ == TLV_AZIMUTH_HEATMAP:
            if ln % (n_range_bins * 4):
                raise PacketError(f"azimuth heatmap of {ln} B does not fit {n_range_bins} range bins")
            iq = np.frombuffer(body, "<i2").astype(np.float32)
            frame.azimuth = (iq[1::2] + 1j * iq[0::2]).astype(np.complex64).reshape(n_range_bins, -1)
        elif typ == TLV_RANGE_DOPPLER:
            if ln % (n_range_bins * 2):
                raise PacketError(f"range-Doppler heatmap of {ln} B does not fit {n_range_bins} range bins")
            m = np.frombuffer(body, "<u2").reshape(n_range_bins, -1).astype(np.float32) * _Q9_DB
            frame.range_doppler = np.fft.fftshift(m, axes=1)
        elif typ == TLV_STATS and ln >= 12:
            frame.stats = struct.unpack_from("<3I", body)
        elif typ == TLV_TEMPERATURE and ln >= 28:
            frame.temp_c = max(struct.unpack_from("<10h", body, 8))
    return frame


def iter_records(path: Path) -> Iterator[tuple[float, bytes]]:
    raw = path.read_bytes()
    off = 0
    while off + RECORD.size <= len(raw):
        t, n = RECORD.unpack_from(raw, off)
        off += RECORD.size
        if off + n > len(raw):
            return
        yield t, raw[off : off + n]
        off += n
