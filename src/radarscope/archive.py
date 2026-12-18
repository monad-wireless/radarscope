"""Continuous archive: every frame of the live sensor, in segments, with a retention limit.

``<dir>/<UTC stamp>_<profile>.bin``   records, the same framing as a recording (replayable)
``<dir>/<UTC stamp>_<profile>.json``  the same sidecar as a recording, written when the segment opens
                                      (so a killed service leaves a readable segment) and again when it closes

A segment ends at each boundary of ``segment_s`` on the UTC clock, when the radar configuration changes and when
the stream stops. ``prune`` removes the oldest closed segments while one of three limits is broken: age, total
size, free space on the disk. It touches only ``*.bin`` files of this directory and their sidecars.
"""

from __future__ import annotations

import json
import logging
import shutil
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from .protocol import RECORD
from .recorder import note_rotor

log = logging.getLogger("radarscope.archive")
GB = 1e9


@dataclass
class Archive:
    directory: Path
    segment_s: float = 3600.0
    max_age_s: float = 30 * 86400.0
    max_bytes: float = 120 * GB
    min_free_bytes: float = 20 * GB
    flush_s: float = 5.0
    error: str | None = None  # the last write error; cleared when a segment opens
    removed: int = 0  # segments removed by the retention limits since the service started
    _fh: BinaryIO | None = None
    _path: Path | None = None
    _key: tuple[int, str] | None = None  # (segment number on the clock, configuration id)
    _failed: tuple[int, str] | None = None  # no second attempt inside a segment that failed
    _meta: dict = field(default_factory=dict)
    _last_scene: str | None = None
    _flushed: float = 0.0

    @property
    def path(self) -> Path | None:
        return self._path if self._fh is not None else None

    def write(self, t_host: float, pkt: bytes, scene: str, lost: int, profile_name: str, config_id: str,
              profile_text: str, source_name: str, rotor: dict | None = None) -> bool:
        """Append one record. True when this call opened a new segment (the caller then prunes)."""
        key = (int(t_host // self.segment_s), config_id)
        if key == self._failed:
            return False
        opened = False
        try:
            if key != self._key:
                self.close()
                self._open(t_host, key, profile_name, profile_text, source_name)
                opened = True
            assert self._fh is not None
            self._fh.write(RECORD.pack(t_host, len(pkt)) + pkt)
            if t_host - self._flushed >= self.flush_s:
                self._fh.flush()
                self._flushed = t_host
        except OSError as e:  # a full or missing disk must never stop the live stream
            self.error = f"{type(e).__name__}: {e}"
            self._failed = key
            log.error("archive write failed, no retry before the next segment: %s", self.error)
            self._drop()
            return False
        m = self._meta
        m["frames"] += 1
        if m["lost_frames_at_start"] is None:
            m["lost_frames_at_start"] = lost
        m["lost_frames_at_end"] = lost
        if scene != self._last_scene:
            m["scenes"].append({"t_unix": t_host, "scene": scene})
            self._last_scene = scene
        if note_rotor(m, t_host, rotor):
            try:  # about once per dwell: a crash or a power cut must not take the segment's angles with it
                self._sidecar()
            except OSError as e:
                self.error = f"{type(e).__name__}: {e}"
        return opened

    def _open(self, t_host: float, key: tuple[int, str], profile_name: str, profile_text: str, source_name: str) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.fromtimestamp(t_host, UTC).strftime("%Y%m%dT%H%M%SZ")
        path, n = self.directory / f"{stamp}_{profile_name}.bin", 0
        while path.exists():  # a stream that restarts inside one second
            n += 1
            path = self.directory / f"{stamp}-{n}_{profile_name}.bin"
        self._fh = open(path, "xb")
        self._path, self._key, self._failed, self.error = path, key, None, None
        self._meta = {"label": "continuous", "note": "", "continuous": True, "source": source_name, "started_unix": t_host,
                      "profile_name": profile_name, "config_id": key[1], "profile": profile_text, "frames": 0,
                      "lost_frames_at_start": None, "lost_frames_at_end": None, "scenes": []}
        self._last_scene, self._flushed = None, t_host
        self._sidecar()
        log.info("archive segment %s", path.name)

    def _sidecar(self) -> None:
        assert self._path is not None
        self._path.with_suffix(".json").write_text(json.dumps(self._meta, indent=2) + "\n")

    def _drop(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
        self._fh, self._key = None, None

    def close(self) -> None:
        """End the running segment. Safe to call when none runs."""
        if self._fh is None:
            return
        try:
            self._fh.close()
            self._meta["stopped_unix"] = time.time()
            self._meta["file"] = self._path.name if self._path else None
            self._sidecar()
        except OSError as e:
            self.error = f"{type(e).__name__}: {e}"
            log.error("archive close failed: %s", self.error)
        self._fh, self._key = None, None

    def segments(self) -> list[Path]:
        """Oldest first: the name starts with the UTC stamp."""
        return sorted(self.directory.glob("*.bin")) if self.directory.is_dir() else []

    def prune(self, now: float | None = None) -> list[str]:
        """Remove the oldest closed segments while a limit is broken. Returns the removed names."""
        now = time.time() if now is None else now
        current = self.path
        items = [(p, p.stat()) for p in self.segments() if p != current]
        total = sum(st.st_size for _, st in items) + (current.stat().st_size if current else 0)
        gone: list[str] = []
        for p, st in items:
            if now - st.st_mtime > self.max_age_s:
                why = "age"
            elif total > self.max_bytes:
                why = "size"
            elif shutil.disk_usage(self.directory).free < self.min_free_bytes:
                why = "free space"
            else:
                break
            p.with_suffix(".json").unlink(missing_ok=True)
            p.unlink()
            total -= st.st_size
            gone.append(p.name)
            log.info("archive removed %s (%s limit)", p.name, why)
        self.removed += len(gone)
        return gone

    def info(self) -> dict:
        sizes = [p.stat().st_size for p in self.segments()]
        names = [p.name for p in self.segments()]
        free = shutil.disk_usage(self.directory).free if self.directory.is_dir() else None
        return {"enabled": True, "dir": str(self.directory), "segment_minutes": round(self.segment_s / 60, 2),
                "max_days": round(self.max_age_s / 86400, 2), "max_gb": round(self.max_bytes / GB, 2),
                "min_free_gb": round(self.min_free_bytes / GB, 2), "segments": len(sizes), "bytes": sum(sizes),
                "oldest": names[0] if names else None, "newest": names[-1] if names else None,
                "writing": self.path.name if self.path else None, "free_bytes": free, "removed": self.removed,
                "error": self.error}
