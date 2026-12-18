"""The activity journal: what happened in the room, as events derived from the frames.

The pipeline says what is true in one frame (tracks, still targets, the people estimate). This
module follows those over time and writes down each change:

    occupied    the people estimate left zero
    vacant      the people estimate stayed at zero for ``vacant_s``
    room        a tracked body went from one room of the plan to another
    path        a track ended: where it started, where it ended, its length, its line on the floor
    stay_start  a still target held one place for ``stay_min_s``
    stay_end    that place lost its still target for ``stay_gap_s``; carries the whole stay

A place is a room of the room plan and, when one is near, a piece of furniture (``Scene.locate``).
Without a room plan the events still come, with positions in the radar's frame and no place names.

This module does no I/O: ``Activity.update`` takes a frame's state and returns events. ``journal.py``
numbers them, stores them and answers questions about them. Positions are in the plan's frame at
the pose of that moment, and ``pose`` is in each ``path`` and ``stay_end``, so a later pose
correction can be applied to old events.

The events describe the radar's detections. A path is a track of the tracker and can be an echo;
a stay is a still target and can be a moving object such as a curtain. Nothing here knows who a
body is, and nothing here is a posture or an activity label.
"""

from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, field

from .pipeline import State
from .scene import Scene

KINDS = ("occupied", "vacant", "room", "path", "stay_start", "stay_end")


@dataclass
class _Walk:
    id: int
    t0: float
    start: dict
    xy: tuple[float, float]  # last kept point, in the frame the line is stored in
    line: list[list[float]]
    length: float = 0.0
    last_t: float = 0.0
    room: str | None = None
    rooms: list[str] = field(default_factory=list)
    want: str | None = None  # a room the body seems to be in now, not yet held long enough
    want_n: int = 0
    z_lo: float | None = None
    z_hi: float | None = None
    z_n: int = 0


@dataclass
class _Stay:
    key: str
    t0: float
    where: dict
    last_t: float
    rates: list[float] = field(default_factory=list)
    strength: list[float] = field(default_factory=list)
    arrived_by: int | None = None
    arrived_height: list[float] | None = None
    open: bool = False


@dataclass
class Activity:
    scene: Scene
    stay_min_s: float = 10.0
    stay_gap_s: float = 20.0
    vacant_s: float = 60.0
    track_gap_s: float = 1.5
    room_hold_frames: int = 8
    path_min_m: float = 0.5
    path_step_m: float = 0.15

    def __post_init__(self) -> None:
        self.walks: dict[int, _Walk] = {}
        self.stays: dict[str, _Stay] = {}
        self.ended: deque[tuple[float, int, dict, list[float] | None]] = deque(maxlen=16)  # paths that ended: for "arrived by"
        self.occupied = False
        self.empty_since: float | None = None
        # time inside the empty spell that nobody watched (the rotor looked elsewhere): it does not count toward vacant
        self.unobserved_s = 0.0
        self._suspended = False
        self._last_t: float | None = None

    def suspend(self) -> None:
        """The engine stops feeding frames for a while (a rotor turned the radar away from the stored pose).

        The next ``update`` first closes what the gap ended, as if the frames had shown nothing new: every walk
        (the tracker restarts with the new window, so a track id can come back for another body), and every stay
        whose gap is longer than ``stay_gap_s``. The unwatched time does not count toward ``vacant``.
        """
        self._suspended = True

    def _resume(self, out: list[dict], t: float) -> None:
        gap = t - self._last_t if self._last_t is not None else 0.0
        if self.empty_since is not None:
            self.unobserved_s += gap
        for tid in list(self.walks):
            self._end_walk(out, self.walks.pop(tid))
        for key in [k for k, s in self.stays.items() if t - s.last_t > self.stay_gap_s]:
            self._end_stay(out, self.stays.pop(key))

    @staticmethod
    def _emit(out: list[dict], kind: str, t: float, **data: object) -> None:
        out.append({"t": round(t, 2), "kind": kind, **data})

    def open_stays(self) -> list[dict]:
        """Stays that run now: they have no ``stay_end`` yet."""
        return [{"at": _place(s.where), "since": round(s.t0, 2)} for s in self.stays.values() if s.open]

    def _where(self, x: float, y: float) -> dict:
        w = self.scene.locate(x, y)
        if w["xy"] is None:  # no room plan: keep the radar's frame
            w["xy"] = [round(x, 2), round(y, 2)]
        return w

    # -- one frame -----------------------------------------------------------------

    def update(self, state: State) -> list[dict]:
        """Follow one frame. Returns the events it caused."""
        out: list[dict] = []
        t = state.t
        if state.scene == "scan":
            return out
        if self._suspended:
            self._suspended = False
            self._resume(out, t)
        self._last_t = t
        # presence of anybody
        if state.people > 0:
            self.empty_since, self.unobserved_s = None, 0.0
            if not self.occupied:
                self.occupied = True
                self._emit(out, "occupied", t, people=state.people)
        elif self.occupied:
            if self.empty_since is None:
                self.empty_since, self.unobserved_s = t, 0.0
            if t - self.empty_since - self.unobserved_s >= self.vacant_s:
                self.occupied = False
                self._emit(out, "vacant", self.empty_since)

        # tracks: rooms and paths
        seen = set()
        for tr in state.tracks:
            if tr.get("shadow"):
                continue
            seen.add(tr["id"])
            w = self._where(tr["x"], tr["y"])
            xy = (w["xy"][0], w["xy"][1])
            walk = self.walks.get(tr["id"])
            if walk is None:
                walk = self.walks[tr["id"]] = _Walk(tr["id"], t, w, xy, [[xy[0], xy[1], 0.0]], last_t=t, room=w["room"],
                                                    rooms=[w["room"]] if w["room"] else [])
            step = ((xy[0] - walk.xy[0]) ** 2 + (xy[1] - walk.xy[1]) ** 2) ** 0.5
            if step >= self.path_step_m:
                walk.length += step
                walk.xy = xy
                walk.line.append([xy[0], xy[1], round(t - walk.t0, 2)])
            walk.last_t = t
            if tr.get("z_lo") is not None and tr.get("z_hi") is not None:
                walk.z_n += 1
                walk.z_lo = tr["z_lo"] if walk.z_lo is None else walk.z_lo + (tr["z_lo"] - walk.z_lo) / walk.z_n
                walk.z_hi = tr["z_hi"] if walk.z_hi is None else walk.z_hi + (tr["z_hi"] - walk.z_hi) / walk.z_n
            if w["room"] and w["room"] != walk.room:
                walk.want_n = walk.want_n + 1 if walk.want == w["room"] else 1
                walk.want = w["room"]
                if walk.want_n >= self.room_hold_frames:
                    self._emit(out, "room", t, track=walk.id, room=w["room"], came_from=walk.room, xy=list(xy))
                    walk.room = w["room"]
                    walk.rooms.append(w["room"])
                    walk.want_n = 0
            else:
                walk.want_n = 0
        for tid in [i for i, w in self.walks.items() if i not in seen and t - w.last_t > self.track_gap_s]:
            self._end_walk(out, self.walks.pop(tid))

        # still targets: stays
        for tg in state.targets:
            if tg.kind != "still" or tg.echo or tg.regular:
                continue  # an echo is a second return of a body that has its own stay; a machine is no body
            w = self._where(tg.x, tg.y)
            key = w["piece"] or f"{w['room'] or 'radar'}:{round(w['xy'][0] * 2) / 2:.1f},{round(w['xy'][1] * 2) / 2:.1f}"
            stay = self.stays.get(key)
            if stay is None:
                stay = self.stays[key] = _Stay(key, t - (tg.dwell_s or 0.0), w, t)
            stay.last_t = t
            if tg.breath_per_min or tg.echo_repeat_per_min:  # the body's own return, or an echo of it
                stay.rates.append(tg.breath_per_min or tg.echo_repeat_per_min)
            stay.strength.append(tg.strength)
            if not stay.open and t - stay.t0 >= self.stay_min_s:
                stay.open = True
                for t_end, tid, end_w, height in reversed(self.ended):  # the walk that brought the body here
                    if stay.t0 - 30.0 <= t_end <= t and _near(end_w["xy"], w["xy"], 1.0):
                        stay.arrived_by, stay.arrived_height = tid, height
                        break
                self._emit(out, "stay_start", t, since=round(stay.t0, 2), at=_place(w), arrived_by=stay.arrived_by)
        for key in [k for k, s in self.stays.items() if t - s.last_t > self.stay_gap_s]:
            self._end_stay(out, self.stays.pop(key))
        return out

    def _end_walk(self, out: list[dict], walk: _Walk) -> None:
        if walk.length < self.path_min_m:
            return
        last = walk.line[-1]
        end_w = self._locate_plan(last[0], last[1])
        height = [round(walk.z_lo, 2), round(walk.z_hi, 2)] if walk.z_lo is not None and walk.z_hi is not None else None
        dur = max(walk.last_t - walk.t0, 1e-6)
        self._emit(out, "path", walk.last_t, track=walk.id, start=round(walk.t0, 2), duration_s=round(dur, 1),
                   length_m=round(walk.length, 2), mean_speed_ms=round(walk.length / dur, 2), rooms=walk.rooms,
                   came_from=_place(walk.start), to=_place(end_w), height_vs_radar_m=height,
                   line=walk.line[:: max(1, len(walk.line) // 200)], pose=asdict(self.scene.pose))
        self.ended.append((walk.last_t, walk.id, end_w, height))

    def _end_stay(self, out: list[dict], stay: _Stay) -> None:
        if not stay.open:
            return
        rates = sorted(stay.rates)
        self._emit(out, "stay_end", stay.last_t, since=round(stay.t0, 2), duration_s=round(stay.last_t - stay.t0, 1),
                   at=_place(stay.where),
                   arrived_by=stay.arrived_by, arrived_height_vs_radar_m=stay.arrived_height,
                   repeat_per_min=rates[len(rates) // 2] if rates else None,
                   repeat_share=round(len(stay.rates) / max(len(stay.strength), 1), 2),
                   strength_db=round(sum(stay.strength) / len(stay.strength), 1), pose=asdict(self.scene.pose))

    def _locate_plan(self, px: float, py: float) -> dict:
        """The place of a point that is already in the plan's frame (or the radar's, without a plan)."""
        if self.scene.plan() is None:
            return {"room": None, "piece": None, "label": None, "on": False, "xy": [px, py]}
        s, b = self.scene.pose.axes()
        dx, dy = px - self.scene.pose.x, py - self.scene.pose.y
        return self.scene.locate(dx * s[0] + dy * s[1], dx * b[0] + dy * b[1])


def _place(w: dict) -> dict:
    return {"room": w["room"], "piece": w["piece"], "label": w["label"], "on": w["on"], "xy": w["xy"]}


def place_name(p: dict) -> str:
    return p["label"] or p["room"] or "unknown place"


def _near(a: list[float], b: list[float], d: float) -> bool:
    return ((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2) ** 0.5 <= d
