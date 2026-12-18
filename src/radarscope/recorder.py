"""Recordings: the raw records of a capture plus a JSON sidecar that says what it is.

``<dir>/<UTC stamp>_<label>.bin``   records, the reader's own framing (replayable)
``<dir>/<UTC stamp>_<label>.json``  profile text, source, label, note, frame counts and
                                    the scene transitions the classifier reported
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from .protocol import RECORD


@dataclass
class Recorder:
    directory: Path
    _fh: BinaryIO | None = None
    _meta: dict = field(default_factory=dict)
    _path: Path | None = None
    _last_scene: str | None = None

    @property
    def active(self) -> bool:
        return self._fh is not None

    @property
    def path(self) -> Path | None:
        return self._path

    def start(self, label: str, note: str, profile_name: str, profile_text: str, source_name: str) -> Path:
        if self._fh is not None:
            raise RuntimeError("a recording is already running")
        slug = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-") or "capture"
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        self.directory.mkdir(parents=True, exist_ok=True)
        self._path = self.directory / f"{stamp}_{slug}.bin"
        self._fh = open(self._path, "xb")
        self._meta = {
            "label": label,
            "note": note,
            "source": source_name,
            "started_unix": time.time(),
            "profile_name": profile_name,
            "profile": profile_text,
            "frames": 0,
            "lost_frames_at_start": None,
            "lost_frames_at_end": None,
            "scenes": [],
        }
        self._last_scene = None
        return self._path

    def write(self, t_host: float, pkt: bytes, scene: str, lost: int, breath_per_min: float | None,
              rotor: dict | None = None) -> None:
        if self._fh is None:
            return
        self._fh.write(RECORD.pack(t_host, len(pkt)) + pkt)
        m = self._meta
        m["frames"] += 1
        if m["lost_frames_at_start"] is None:
            m["lost_frames_at_start"] = lost
        m["lost_frames_at_end"] = lost
        if scene != self._last_scene:
            m["scenes"].append({"t_unix": t_host, "scene": scene, "breath_per_min": breath_per_min})
            self._last_scene = scene
        note_rotor(m, t_host, rotor)

    def stop(self) -> dict:
        if self._fh is None or self._path is None:
            raise RuntimeError("no recording is running")
        self._fh.close()
        self._fh = None
        self._meta["stopped_unix"] = time.time()
        self._meta["file"] = self._path.name
        self._path.with_suffix(".json").write_text(json.dumps(self._meta, indent=2) + "\n")
        return self._meta


def note_rotor(meta: dict, t_host: float, rotor: dict | None) -> bool:
    """Append the rotor's angle to a sidecar when it changes, so a later reader knows where each frame looked.

    The record format has no field for it; without this list a frame of a turning radar is not usable later.
    True when an entry was added (the archive then rewrites its sidecar, so a crash keeps the angles).
    """
    if rotor is None:
        return False
    key = (rotor["turn_deg"], rotor["moving"])
    log = meta.setdefault("rotor", [])
    if log and (log[-1]["turn_deg"], log[-1]["moving"]) == key:
        return False
    log.append({"t_unix": t_host, "deg": rotor["deg"], "turn_deg": rotor["turn_deg"], "moving": rotor["moving"]})
    return True
