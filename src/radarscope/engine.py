"""The service loop: source -> parse -> pipeline and room model -> recorder and subscribers.

The engine owns one stream at a time. ``request_live`` and ``request_replay`` switch it:
the running stream is closed (the reader sends ``sensorStop``), then the next one starts.
A replay returns to the live sensor when the recording ends.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from contextlib import aclosing
from dataclasses import dataclass, field
from pathlib import Path

from .pipeline import Pipeline, Settings, State
from .profile import CLASSIFYING, Profile
from .protocol import PacketError, parse_packet
from .recorder import Recorder
from .room import Annotations, RoomModel
from .sources import ReplaySource, Source, SourceError

log = logging.getLogger("radarscope.engine")


@dataclass
class Engine:
    profiles: dict[str, Profile]
    sensor: Callable[[Profile], Source]  # builds the live source for a profile
    recorder: Recorder
    settings: Settings = field(default_factory=Settings)
    profile_name: str = "presence_5hz"
    replay: Path | None = None  # start with a recording instead of the sensor
    retry_s: float = 5.0
    loop_source: bool = True  # False: return when the first stream ends (record, tests)
    replay_speed: float = 1.0
    state_dir: Path | None = None  # where the room models and the annotations are kept; None: memory only
    room_save_s: float = 60.0

    def __post_init__(self) -> None:
        self.live_profile = self.profile_name
        self.pipeline = Pipeline(self.profiles[self.profile_name], self.settings)
        self.room = self._open_room(self.profile_name)
        self.annotations = Annotations(self.state_dir / "annotations.json" if self.state_dir else None)
        self.subscribers: set[asyncio.Queue[dict]] = set()
        self.status: dict = {"source": None, "mode": "replay" if self.replay else "live", "profile": self.profile_name,
                             "up": False, "error": None, "fps": 0.0, "bad_packets": 0, "replay_file": None}
        self.counters = {"frames": 0, "stream_starts": 0, "stream_errors": 0}
        self.last: State | None = None
        self._switch = asyncio.Event()
        self._pending: tuple[str, object] | None = None

    # -- room model on disk --------------------------------------------------------

    def _room_path(self, name: str) -> Path | None:
        return self.state_dir / f"room-{name}.npz" if self.state_dir else None

    def _open_room(self, name: str) -> RoomModel:
        room = RoomModel(self.profiles[name], self.settings, profile_name=name)
        path = self._room_path(name)
        if path is not None and room.load(path):
            log.info("continued the room model %s (%d frames)", path.name, room.frames)
        return room

    def save_room(self) -> None:
        path = self._room_path(self.room.profile_name)
        if path is not None and self.room.frames:
            self.room.save(path)

    def reset_room(self) -> None:
        self.room.reset()
        path = self._room_path(self.room.profile_name)
        if path is not None:
            path.unlink(missing_ok=True)

    # -- control -------------------------------------------------------------------

    def request_live(self, profile_name: str | None = None) -> None:
        name = profile_name or self.live_profile
        if name not in self.profiles:
            raise KeyError(name)
        self._pending = ("live", name)
        self._switch.set()

    def request_replay(self, path: Path, profile_name: str) -> None:
        self._pending = ("replay", (path, profile_name if profile_name in self.profiles else "presence_5hz"))
        self._switch.set()

    def subscribe(self) -> asyncio.Queue[dict]:
        q: asyncio.Queue[dict] = asyncio.Queue(maxsize=4)
        self.subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict]) -> None:
        self.subscribers.discard(q)

    def hello(self) -> dict:
        p, s = self.pipeline, self.settings
        return {
            "type": "hello",
            "grid": p.grid_meta,
            "frame_rate_hz": p.fs,
            "range_bin_m": p.profile.range_bin_m,
            "range_axis": {"first_m": round(float(p.ranges[0]), 4), "step_m": p.profile.range_bin_m, "n": len(p.ranges)},
            "settings": {"moving_points_min": s.moving_points_min, "micro_db": s.micro_db, "acf_min": s.acf_min,
                         "window_s": s.window_s, "quiet_s": s.quiet_s, "r_min_m": s.r_min_m, "r_max_m": s.r_max_m,
                         "point_speed_min": s.point_speed_min},
            "status": self.public_status(),
        }

    def public_status(self) -> dict:
        return {**self.status, "recording": self.recorder.path.name if self.recorder.active and self.recorder.path else None}

    def start_recording(self, label: str, note: str) -> Path:
        prof = self.profiles[self.status["profile"]]
        return self.recorder.start(label, note, self.status["profile"], prof.text, str(self.status["source"]))

    def _publish(self, msg: dict) -> None:
        for q in self.subscribers:
            if q.full():
                q.get_nowait()  # a slow client loses old frames, never blocks the loop
            q.put_nowait(msg)

    # -- loop ----------------------------------------------------------------------

    def _next_source(self) -> tuple[Source, str, str]:
        if self._pending is not None:
            kind, arg = self._pending
            self._pending = None
            if kind == "replay":
                path, name = arg  # type: ignore[misc]
                return ReplaySource(path, self.replay_speed), name, "replay"
            self.live_profile = str(arg)
        elif self.replay is not None:
            path, self.replay = self.replay, None
            return ReplaySource(path, self.replay_speed), self.profile_name, "replay"
        return self.sensor(self.profiles[self.live_profile]), self.live_profile, "live"

    async def run(self) -> None:
        while True:
            self._switch.clear()
            source, name, mode = self._next_source()
            profile = self.profiles[name]
            self.pipeline = Pipeline(profile, self.settings, classify=name in CLASSIFYING)  # a new stream, a new window
            if mode == "live" and name != self.room.profile_name:
                self.save_room()
                self.room = self._open_room(name)  # other thresholds, other shares: one model per profile
            save_every = max(1, int(self.room_save_s * profile.frame_rate_hz))
            self.status.update(source=source.name, mode=mode, profile=name, up=False, error=None, fps=0.0,
                               replay_file=source.name.split(":", 1)[1] if mode == "replay" else None)
            self.last = None
            self.counters["stream_starts"] += 1
            self._publish({"type": "hello", **{k: v for k, v in self.hello().items() if k != "type"}})
            t_mark, n_mark = time.monotonic(), 0
            try:
                async with aclosing(source.records()) as records:
                    async for t_host, pkt in records:
                        try:
                            frame = parse_packet(t_host, pkt, profile.n_range_bins)
                        except PacketError as e:
                            self.status["bad_packets"] += 1
                            log.warning("dropped a packet: %s", e)
                            continue
                        state = self.pipeline.push(frame)
                        if mode == "live":
                            self.room.add(frame, [t for t in state.targets if t.kind == "still"])
                            if self.room.frames % save_every == 0:
                                await asyncio.to_thread(self.save_room)
                        self.last = state
                        self.counters["frames"] += 1
                        self.status.update(up=True, error=None)
                        n_mark += 1
                        now = time.monotonic()
                        if now - t_mark >= 2.0:
                            self.status["fps"] = round(n_mark / (now - t_mark), 2)
                            t_mark, n_mark = now, 0
                        breath = next((t.breath_per_min for t in state.targets if t.breath_per_min), None)
                        self.recorder.write(t_host, pkt, state.scene, state.lost_frames, breath)
                        msg = state.to_json()
                        msg["type"] = "frame"
                        msg["status"] = self.public_status()
                        self._publish(msg)
                        if self._switch.is_set():
                            break
                self.status.update(up=False, error=None if self._switch.is_set() else "source ended", fps=0.0)
            except SourceError as e:
                log.error("%s", e)
                self.counters["stream_errors"] += 1
                self.status.update(up=False, error=str(e), fps=0.0)
            if self.recorder.active:
                log.warning("stream stopped during a recording; closing %s", self.recorder.path)
                self.recorder.stop()
            if mode == "live":
                self.save_room()
            self._publish({"type": "status", "status": self.public_status()})
            if not self.loop_source:
                return
            if mode == "replay" and self._pending is None:
                self._pending = ("live", self.live_profile)  # a finished replay returns to the sensor
                continue
            if not self._switch.is_set():
                try:
                    await asyncio.wait_for(self._switch.wait(), self.retry_s)
                except TimeoutError:
                    pass
