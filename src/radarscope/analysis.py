"""Offline pass over a recording: what the classifier says about it, and its sidecar."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import numpy as np

from .pipeline import Pipeline, Settings
from .profile import CLASSIFYING, Profile
from .protocol import iter_records, parse_packet


def read_sidecar(path: Path) -> dict:
    side = path.with_suffix(".json")
    return json.loads(side.read_text()) if side.exists() else {}


def recording_profile(path: Path, profiles: dict[str, Profile]) -> str:
    name = read_sidecar(path).get("profile_name", "presence_5hz")
    return name if name in profiles else "presence_5hz"


def analyze(path: Path, profile: Profile, settings: Settings, classify: bool = True) -> dict:
    pipe = Pipeline(profile, settings, classify=classify)
    scenes: Counter[str] = Counter()
    timeline: list[tuple[float, str]] = []
    rates: list[float] = []
    quals: list[float] = []
    still_ranges: list[float] = []
    n = lost = 0
    t0 = None
    for t, pkt in iter_records(path):
        st = pipe.push(parse_packet(t, pkt, profile.n_range_bins))
        t0 = t if t0 is None else t0
        n += 1
        lost = st.lost_frames
        if not st.ready:
            continue
        scenes[st.scene] += 1
        if not timeline or timeline[-1][1] != st.scene:
            timeline.append((round(t - t0, 1), st.scene))
        if st.maps is not None:
            for tg in st.targets:
                if tg.kind == "still":
                    still_ranges.append(tg.range_m)
                    if tg.breath_per_min is not None:
                        rates.append(tg.breath_per_min)
                        quals.append(tg.breath_quality or 0.0)
    total = sum(scenes.values()) or 1
    return {
        "file": path.name,
        "frames": n,
        "lost_frames": lost,
        "seconds": round(n * profile.frame_period_s, 1),
        "scene_share": {k: round(v / total, 3) for k, v in scenes.most_common()},
        "timeline": timeline,
        "still_target_updates": len(still_ranges),
        "still_range_m_median": round(float(np.median(still_ranges)), 2) if still_ranges else None,
        "breath_estimates": len(rates),
        "breath_per_min_p10_p50_p90": [round(float(x), 1) for x in np.percentile(rates, [10, 50, 90])] if rates else None,
        "breath_quality_median": round(float(np.median(quals)), 2) if quals else None,
    }


def analyze_recording(path: Path, profiles: dict[str, Profile], settings: Settings) -> dict:
    name = recording_profile(path, profiles)
    return {"profile": name, **analyze(path, profiles[name], settings, classify=name in CLASSIFYING)}
