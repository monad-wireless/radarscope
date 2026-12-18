"""The service loop: source -> parse -> pipeline and room model -> recorder and subscribers.

The engine owns one stream at a time. ``request_live`` and ``request_replay`` switch it:
the running stream is closed (the reader sends ``sensorStop``), then the next one starts.
A replay returns to the live sensor when the recording ends.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass, field
from pathlib import Path

from .activity import Activity
from .analysis import recording_profile
from .archive import Archive
from .events import EventBus, LatencyStats
from .journal import Journal
from .pgsink import Db, PgSink
from .pipeline import Pipeline, Settings, State
from .profile import CLASSIFYING, DEFAULT, PACKAGED, Profile
from .protocol import PacketError, parse_packet
from .recorder import Recorder
from .room import Annotations, RoomModel
from .rotor import Rotor
from .scene import Scene
from .sources import ReplaySource, Source, SourceError

log = logging.getLogger("radarscope.engine")


@dataclass
class Engine:
    profiles: dict[str, Profile]
    sensor: Callable[[Profile], Source]  # builds the live source for a profile
    recorder: Recorder
    settings: Settings = field(default_factory=Settings)
    profile_name: str = DEFAULT
    replay: Path | None = None  # start with a recording instead of the sensor
    retry_s: float = 5.0
    loop_source: bool = True  # False: return when the first stream ends (record, tests)
    replay_speed: float = 1.0
    state_dir: Path | None = None  # where the room models and the annotations are kept; None: memory only
    room_save_s: float = 60.0
    defer_still: bool = True  # live streams: compute still targets off the frame path
    archive: Archive | None = None  # every live frame, in segments with a retention limit; None: off
    # (source name, floor, connect): push the activity journal to a database; None: the journal stays on disk only
    database: tuple[str, str | None, Callable[[], Awaitable[Db]]] | None = None
    # a pan rotor under the radar; None: the radar stands still. Live frames carry its pose, a new dwell starts a new
    # window, and the room model and the activity journal take only settled frames at 0 deg (the stored pose)
    rotor: Rotor | None = None

    def __post_init__(self) -> None:
        self._prune: asyncio.Future | None = None
        if self.profile_name not in self.profiles:
            self.profile_name = next(iter(self.profiles))
        self.live_profile = self.profile_name
        self.pipeline = Pipeline(self.profiles[self.profile_name], self.settings)
        self.room = self._open_room(self.profile_name)
        self.annotations = Annotations(self.state_dir / "annotations.json" if self.state_dir else None)
        self.scene = Scene(self.state_dir)
        self.activity = Activity(self.scene)
        self.journal = Journal(self.state_dir / "events" if self.state_dir else None)
        self.sink = PgSink(self.journal, self.database[0], self.database[1], self.database[2]) if self.database else None
        self.subscribers: set[asyncio.Queue[dict]] = set()
        self.status: dict = {"source": None, "mode": "replay" if self.replay else "live", "profile": self.profile_name,
                             "up": False, "error": None, "fps": 0.0, "bad_packets": 0, "replay_file": None}
        self.counters = {"frames": 0, "stream_starts": 0, "stream_errors": 0}
        self.last: State | None = None
        self._switch = asyncio.Event()
        self._pending: tuple[str, object] | None = None
        self.bus = EventBus()
        self.latency = LatencyStats()
        # how each profile came to be: packaged, designed from a request, or raw commands from a client
        self.origins: dict[str, dict] = {n: {"origin": "packaged", "title": PACKAGED.get(n, n)} for n in self.profiles}
        self.applied_unix = time.time()
        self._dwell_seen: int | None = None
        self.rotor_pose: dict | None = None  # the rotor's pose at the newest live frame
        if self.rotor is not None:
            self.rotor.emit = self.bus.emit
            self.rotor.occupied = lambda: bool(self.last is not None and self.last.tracks)

    # -- the configuration as the service API shows it -----------------------------

    def apply_profile(self, name: str, profile: Profile, origin: dict) -> None:
        """Register ``profile`` under ``name`` and switch the sensor to it."""
        self.profiles[name] = profile
        self.origins[name] = origin
        self.request_live(name)

    def config(self, name: str | None = None) -> dict:
        name = name or self.status["profile"]
        prof = self.profiles[name]
        return {"id": prof.config_id, "name": name, **self.origins.get(name, {"origin": "packaged"}),
                "classifies": name in CLASSIFYING or name not in PACKAGED,
                "applied_unix": round(self.applied_unix, 3), "cfg": prof.text, "derived": prof.derived()}

    def labels(self, state: State) -> dict:
        """The scene in one object: what a consumer that wants labels, not data, reads."""
        # a consumer of labels gets bodies, not echoes and not machines
        stills = [t for t in state.targets if t.kind == "still" and not t.echo and not t.regular]
        return {
            "t": state.t, "frame_number": state.frame_number, "config_id": self.pipeline.profile.config_id,
            "mode": self.status["mode"], "ready": state.ready, "scene": state.scene, "people": state.people,
            "tracks": [{k: v for k, v in t.items() if k != "trail"} for t in state.tracks],
            "parked": state.parked,
            "still": [{"x": t.x, "y": t.y, "range_m": t.range_m, "azimuth_deg": t.azimuth_deg, "strength_db": t.strength,
                       "dwell_s": t.dwell_s, "repeat_per_min": t.breath_per_min or t.echo_repeat_per_min,
                       "repeat_score": t.breath_quality, "move_mm": t.move_mm, "cycle_cv": t.cycle_cv} for t in stills],
            "quality": {"fps": self.status["fps"], "lost_frames": state.lost_frames, "bad_packets": self.status["bad_packets"],
                        "radar": state.radar, "service_latency": self.latency.summary()},
            **({"rotor": self.rotor_pose} if self.rotor_pose is not None else {}),
        }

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
            "speed_axis": {"step_ms": round(p.profile.speed_bin_ms, 4), "n": p.profile.n_doppler, "moving_from_ms": round(p.speed_min, 3)},
            "config": self.config(self.status["profile"]) if self.status["profile"] in self.profiles else None,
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

    @staticmethod
    async def _still(pipeline: Pipeline, window) -> None:  # noqa: ANN001
        pipeline.still_result = await asyncio.to_thread(pipeline._still_from_window, window)

    def _publish(self, msg: dict) -> None:
        for q in self.subscribers:
            if q.full():
                q.get_nowait()  # a slow client loses old frames, never blocks the loop
            q.put_nowait(msg)

    # -- loop ----------------------------------------------------------------------

    def _new_pipeline(self, name: str, mode: str) -> Pipeline:
        # a profile a client sent classifies; room_scan does not
        p = Pipeline(self.profiles[name], self.settings, classify=name in CLASSIFYING or name not in PACKAGED)
        # live: the still-target stage (tens of ms once per second) runs in a worker thread, so no frame waits for it
        p.defer_still = self.defer_still and mode == "live"
        return p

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
            # a recording plays with the profile it was made with, not with the service's start profile
            return ReplaySource(path, self.replay_speed), recording_profile(path, self.profiles), "replay"
        return self.sensor(self.profiles[self.live_profile]), self.live_profile, "live"

    async def run(self) -> None:
        if self.archive is not None:
            await asyncio.to_thread(self.archive.prune)
        while True:
            self._switch.clear()
            source, name, mode = self._next_source()
            profile = self.profiles[name]
            self.pipeline = self._new_pipeline(name, mode)  # a new stream, a new window
            still_task: asyncio.Task | None = None
            rotor = self.rotor if mode == "live" else None  # a replay is another time: the rotor's pose now is not its pose
            if self.rotor is not None:
                self.rotor.set_live(mode == "live")  # the automatic tour pauses during a replay
            self.rotor_pose, self._dwell_seen = None, None
            self.applied_unix = time.time()
            if mode == "live" and name != self.room.profile_name:
                self.save_room()
                self.room = self._open_room(name)  # other thresholds, other shares: one model per profile
            save_every = max(1, int(self.room_save_s * profile.frame_rate_hz))
            self.status.update(source=source.name, mode=mode, profile=name, up=False, error=None, fps=0.0,
                               replay_file=source.name.split(":", 1)[1] if mode == "replay" else None)
            self.last = None
            self.counters["stream_starts"] += 1
            self._publish({"type": "hello", **{k: v for k, v in self.hello().items() if k != "type"}})
            self.bus.emit("config", {**self.config(name), "mode": mode, "source": source.name})
            t_mark, n_mark = time.monotonic(), 0
            label_every = max(1, round(profile.frame_rate_hz))
            try:
                async with aclosing(source.records()) as records:
                    async for t_host, pkt in records:
                        try:
                            frame = parse_packet(t_host, pkt, profile.n_range_bins)
                        except PacketError as e:
                            self.status["bad_packets"] += 1
                            log.warning("dropped a packet: %s", e)
                            continue
                        rp = self.rotor_pose = rotor.pose() if rotor is not None else None
                        if rp is not None and rp["settled"] and rp["dwell_id"] != self._dwell_seen:
                            # the rotor arrived and settled: a new static scene, so a new window (tracks, clutter, still targets)
                            if self._dwell_seen is not None:
                                self.pipeline = self._new_pipeline(name, mode)
                                still_task = None
                            self._dwell_seen = rp["dwell_id"]
                        # with a rotor, the room model and the journal take settled frames at 0 deg only (the stored pose)
                        at_home = rp is None or rp["home"]
                        state = self.pipeline.push(frame)
                        if self.pipeline.still_job is not None and (still_task is None or still_task.done()):
                            job, self.pipeline.still_job = self.pipeline.still_job, None
                            still_task = asyncio.create_task(self._still(self.pipeline, job))
                        if mode == "live" and at_home:
                            self.room.add(frame, [t for t in state.targets if t.kind == "still" and not t.echo and not t.regular])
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
                        self.recorder.write(t_host, pkt, state.scene, state.lost_frames, breath, rp)
                        if mode == "live" and self.archive is not None and self.archive.write(
                                t_host, pkt, state.scene, state.lost_frames, name, profile.config_id, profile.text, source.name, rp):
                            # a new segment: apply the retention limits, off the frame path
                            self._prune = asyncio.ensure_future(asyncio.to_thread(self.archive.prune))
                        msg = state.to_json()
                        msg["type"] = "frame"
                        msg["status"] = self.public_status()
                        # service delay: last byte of the packet at the reader -> the event leaves the loop
                        age_ms = (time.time() - t_host) * 1e3 if mode == "live" else None
                        if age_ms is not None:
                            self.latency.add(age_ms)
                        msg["service_ms"] = round(age_ms, 2) if age_ms is not None else None
                        if rp is not None:
                            msg["rotor"] = rp
                        # the journal follows the live room only: a replay is another time, and often another place.
                        # With a rotor: only at 0 deg, and only once the new window is ready, or a turn away would end
                        # every stay and a still body would look like a new arrival after each tour.
                        journal = mode == "live" and at_home and (rp is None or state.ready)
                        if rp is not None and not journal:
                            self.activity.suspend()  # the next fed frame first closes what the unwatched time ended
                        happened = self.journal.append(self.activity.update(state)) if journal else []
                        if happened:
                            msg["activity"] = [{k: v for k, v in ev.items() if k != "line"} for ev in happened]
                            for ev in happened:
                                self.bus.emit("activity", ev, ev["t"])
                            if self.sink is not None:
                                self.sink.notify()  # sets a flag: the loop never waits for the database
                        self._publish(msg)
                        self.bus.emit("frame", {"t": state.t, "frame_number": state.frame_number, "config_id": profile.config_id,
                                                "scene": state.scene, "people": state.people, "points": state.points,
                                                "tracks": [{k: v for k, v in t.items() if k != "trail"} for t in state.tracks],
                                                "doppler": state.doppler, "service_ms": msg["service_ms"],
                                                **({"rotor": rp} if rp is not None else {})}, state.t)
                        if self.counters["frames"] % label_every == 0:
                            self.bus.emit("labels", self.labels(state), state.t)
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
            if self.archive is not None:
                self.archive.close()
            if mode == "live":
                self.save_room()
            self._publish({"type": "status", "status": self.public_status()})
            self.bus.emit("status", self.public_status())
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
