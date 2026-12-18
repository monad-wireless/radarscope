"""HTTP and WebSocket surface. docs/api.md describes every endpoint and message.

    GET    /                               the single-page app (Live, Room, Recordings, System)
    GET    /healthz                        200 while frames arrive, 503 otherwise
    GET    /metrics                        Prometheus text format
    GET    /api/status                     stream state, scene, targets
    GET    /api/system                     version, profiles, the running profile, classifier settings
    POST   /api/live                       {"profile": "..."}: switch the sensor profile, or leave a replay
    POST   /api/record/start               {"label": "...", "note": "..."}
    POST   /api/record/stop
    GET    /api/recordings                 recordings with their sidecars, newest first
    GET    /api/archive?limit=48           the continuous archive: limits, size, newest closed segments
                                           (a segment name works in the four /api/recordings/{name} calls)
    GET    /api/recordings/{name}/analysis the classifier's offline summary
    GET    /api/recordings/{name}/file     the raw records
    POST   /api/recordings/{name}/replay   play it through the pipeline, then return to the sensor
    DELETE /api/recordings/{name}          remove the recording and its sidecar
    GET    /api/room                       the room model and the names given to places
    POST   /api/room/reset                 empty the model of the running profile (names stay)
    POST   /api/room/annotations           {"label": "...", "x": .., "y": .., "z": ..}: name a place
    DELETE /api/room/annotations/{id}
    WS     /ws                             "hello" at each stream start, then one "frame" per radar frame
    GET    /api/v1/rotor                   the pan rotor: state, pose, schedule (ETag), counters; 404 without a rotor
    PUT    /api/v1/rotor/schedule          manual | sectors, dwell, periodicity (If-Match); DELETE: back to the config file
    POST   /api/v1/rotor/{home,goto,stop}  202 and the state; follow the "rotor" events

When a token is configured, every POST and DELETE needs the header ``X-Radarscope-Token``.
Reading stays open: the stream holds no credentials, and a viewer must work on a wall display.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from . import __version__, asyncapi
from .analysis import analyze_recording, read_sidecar, recording_profile
from .designer import Spec, design
from .engine import Engine
from .events import TYPES, parse_types
from .pipeline import SCENES
from .profile import PACKAGED, Profile, ProfileError, parse_profile
from .rotor import LIMIT_DEG, MODES, ORDERS, RotorError, Schedule
from .scene import Pose

STATIC = Path(__file__).parent / "static"


class SpecModel(BaseModel):
    """What a client needs from the radar, in physical terms. Every field is optional."""

    model_config = ConfigDict(extra="forbid")
    max_range_m: float = Field(4.5, ge=0.5, le=20, description="Farthest distance of interest (m). 80 % of the sampled range is usable.")
    range_resolution_m: float = Field(0.044, ge=0.04, le=0.5, description="Range bin (m). 0.044 is the finest this device gives.")
    max_speed_ms: float = Field(4.0, ge=0.5, le=13, description="Fastest radial speed without ambiguity (m/s).")
    speed_resolution_ms: float = Field(0.13, ge=0.02, le=2, description="Speed bin (m/s).")
    frame_rate_hz: float = Field(8.0, ge=0.5, le=30, description="Frames per second.")
    points: bool = Field(True, description="Detections with position, radial speed and SNR. Needed for movers and tracks.")
    azimuth_heatmap: bool = Field(True, description="Complex range x antenna data. Needed for still people and the room image.")
    range_doppler_heatmap: bool = Field(False, description="The radar's range x speed map. Large: it limits the frame rate.")
    range_profile: bool = Field(False, description="Power per range bin.")
    clutter_removal: str = Field("host", pattern="^(host|firmware)$",
                                 description='"host" keeps static returns; "firmware" sends movers only.')
    cfar_db: float = Field(15.0, ge=3, le=30, description="Detection threshold (dB). Lower gives more points and more noise.")
    second_peak: float = Field(0.5, ge=0.05, le=1, description="Report a second direction per range bin from this share of the first.")


class PoseModel(BaseModel):
    """Where the radar is in the scan's frame (metres, Z up)."""

    model_config = ConfigDict(extra="forbid")
    x: float = Field(ge=-50, le=50)
    y: float = Field(ge=-50, le=50)
    z: float = Field(ge=-50, le=50)
    yaw_deg: float = Field(ge=-180, le=180, description="Boresight on the floor plane, from the scan's +Y axis toward +X.")
    mirror: bool = Field(False, description="True when the radar's +x axis points to the left of its boresight.")


class PartEdit(BaseModel):
    """What a person changed on one piece of furniture. Each field given replaces that field of the piece's edits."""

    model_config = ConfigDict(extra="forbid")
    dx: float | None = Field(None, ge=-20, le=20, description="Shift from the scanned place along the plan's x (m).")
    dy: float | None = Field(None, ge=-20, le=20, description="Shift from the scanned place along the plan's y (m).")
    yaw_deg: float | None = Field(None, ge=-360, le=360, description="Turn about the piece's centre, counter-clockwise from above.")
    label: str | None = Field(None, max_length=40, description='The name people read. "" gives the scanner\'s name back.')
    category: str | None = Field(None, pattern="^(sofa|chair|table|bed|cabinet|television|appliance|stairs|furniture)$")
    hidden: bool | None = Field(None, description="True: the piece is not in the room (the scanner saw one that is not there).")


class ConfigRequest(BaseModel):
    """Exactly one of the three."""

    model_config = ConfigDict(extra="forbid")
    profile: str | None = Field(None, description="Name of a packaged profile.")
    spec: SpecModel | None = Field(None, description="What you need; the service designs the chirp.")
    cfg: str | None = Field(None, max_length=8000, description="Raw commands of the out-of-box demo.")


class RecordStart(BaseModel):
    label: str = Field(min_length=1, max_length=60)
    note: str = Field(default="", max_length=300)


class LiveRequest(BaseModel):
    profile: str


class Annotation(BaseModel):
    label: str = Field(min_length=1, max_length=40)
    x: float = Field(ge=-20, le=20)
    y: float = Field(ge=-20, le=20)
    z: float = Field(ge=-20, le=20)


class ScheduleModel(BaseModel):
    """What the rotor does by itself. Every field is optional; an absent field takes its default."""

    model_config = ConfigDict(extra="forbid")
    mode: str = Field("manual", pattern=f"^({'|'.join(MODES)})$", description="manual: API commands only. sectors: tours of the sectors.")
    sectors: list[float] = Field([-60.0, 0.0, 60.0], min_length=1, max_length=24,
                                 description=f"Angles of one tour (deg, |a| <= {LIMIT_DEG:g}). 0 is the pose stored in the scene.")
    order: str = Field("pingpong", pattern=f"^({'|'.join(ORDERS)})$",
                       description="pingpong: every other tour backwards. cycle: always as listed.")
    dwell_s: float = Field(60.0, description="Still time at each sector after settling. At least the pipeline's warm-up.")
    settle_s: float = Field(1.0, ge=0, le=30, description="After a move, before frames count as still.")
    cycle_every_s: float = Field(0.0, ge=0,
                                 description="0: tours back to back. > 0: rest at rest_deg and start one tour every this many seconds.")
    rest_deg: float = Field(0.0, ge=-LIMIT_DEG, le=LIMIT_DEG, description="Where the rotor waits between tours.")
    home_every_cycles: int = Field(20, ge=0, le=10000,
                                   description="Home again after this many tours; 0: only when the position is unknown.")
    hold_while_tracking_s: float = Field(0.0, ge=0, le=3600,
                                         description="> 0: stay on a sector while a body is tracked, up to this much longer.")


class GotoRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    deg: float = Field(ge=-LIMIT_DEG, le=LIMIT_DEG, description="Absolute angle. 0 is the hall edge and the stored scene pose.")


class Revalidated(StaticFiles):
    """The app's files, each with ``Cache-Control: no-cache``.

    A browser then asks on every load if its copy is current (a 304 answer of a few bytes). Without the
    header it guesses a lifetime, and after an update it runs new and old modules together.
    """

    def file_response(self, *args, **kwargs) -> Response:  # noqa: ANN002, ANN003
        response = super().file_response(*args, **kwargs)
        response.headers["cache-control"] = "no-cache"
        return response


def create_app(engine: Engine, token: str = "") -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        task = asyncio.create_task(engine.run())
        # the database sink follows the journal beside the radar loop, and retries by itself
        push = asyncio.create_task(engine.sink.run()) if engine.sink is not None else None
        # the rotor keeps its link open and runs its schedule beside the radar loop
        turn = asyncio.create_task(engine.rotor.run()) if engine.rotor is not None else None
        try:
            yield
        finally:
            for t in (task, push, turn):
                if t is None:
                    continue
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass
            if engine.recorder.active:
                engine.recorder.stop()
            if engine.archive is not None:
                engine.archive.close()
            engine.journal.close()
            if engine.status["mode"] == "live":
                engine.save_room()

    def writer(x_radarscope_token: str = Header(default="")) -> None:
        if token and not secrets.compare_digest(x_radarscope_token.encode(), token.encode()):
            raise HTTPException(401, "this action needs the access token")

    app = FastAPI(title="radarscope", version=__version__, lifespan=lifespan)
    rec_dir = engine.recorder.directory

    def recording(name: str) -> Path:
        # only a file that the listing itself would show; never a path from the client
        for p in [*rec_dir.glob("*.bin"), *(engine.archive.segments() if engine.archive else [])]:
            if p.name == name:
                return p
        raise HTTPException(404, "no such recording")

    def active_recording() -> str | None:
        return engine.recorder.path.name if engine.recorder.active and engine.recorder.path else None

    def listed(p: Path) -> dict:
        m = read_sidecar(p)
        dur = (m["stopped_unix"] - m["started_unix"]) if "stopped_unix" in m else None
        return {"name": p.name, "bytes": p.stat().st_size, "label": m.get("label"), "note": m.get("note"),
                "started_unix": m.get("started_unix"), "seconds": round(dur, 1) if dur else None,
                "frames": m.get("frames"), "profile": m.get("profile_name", "presence_5hz"), "has_sidecar": bool(m)}

    # The page names its files under /static/<build>/, and the build changes with any file. So after an
    # update no browser can run a module it kept from before, whatever it cached and for how long.
    files = [p for p in sorted(STATIC.rglob("*")) if p.is_file()]
    build = hashlib.sha256("".join(f"{p.name}:{p.stat().st_mtime_ns}:{p.stat().st_size};" for p in files).encode()).hexdigest()[:12]
    page = (STATIC / "index.html").read_text().replace("/static/", f"/static/{build}/")
    app.mount(f"/static/{build}", Revalidated(directory=STATIC), name="static-build")
    app.mount("/static", Revalidated(directory=STATIC), name="static")

    @app.get("/")
    async def index() -> Response:
        return Response(page, media_type="text/html", headers={"cache-control": "no-cache"})

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        up = bool(engine.status["up"])
        return JSONResponse({"up": up, "error": engine.status["error"], "version": __version__}, status_code=200 if up else 503)

    @app.get("/metrics", response_class=PlainTextResponse)
    async def metrics() -> str:
        st, last, c = engine.status, engine.last, engine.counters
        live = st["mode"] == "live"
        lines = [
            "# HELP radarscope_info Version and running profile.", "# TYPE radarscope_info gauge",
            f'radarscope_info{{version="{__version__}",profile="{st["profile"]}",mode="{st["mode"]}"}} 1',
            "# HELP radarscope_up 1 while radar frames arrive from the live sensor.", "# TYPE radarscope_up gauge",
            f"radarscope_up {int(bool(st['up']) and live)}",
            "# HELP radarscope_frame_rate_hz Frames per second over the last 2 s.", "# TYPE radarscope_frame_rate_hz gauge",
            f"radarscope_frame_rate_hz {st['fps']}",
            "# HELP radarscope_frames_total Frames processed since the service started.", "# TYPE radarscope_frames_total counter",
            f"radarscope_frames_total {c['frames']}",
            "# HELP radarscope_lost_frames Frames the radar numbered but the stream did not deliver, this stream.",
            "# TYPE radarscope_lost_frames gauge",
            f"radarscope_lost_frames {last.lost_frames if last else 0}",
            "# HELP radarscope_bad_packets_total Packets dropped by the parser.", "# TYPE radarscope_bad_packets_total counter",
            f"radarscope_bad_packets_total {st['bad_packets']}",
            "# HELP radarscope_stream_starts_total Streams opened (sensor starts, profile switches, replays).",
            "# TYPE radarscope_stream_starts_total counter",
            f"radarscope_stream_starts_total {c['stream_starts']}",
            "# HELP radarscope_stream_errors_total Streams that ended with a reader error.",
            "# TYPE radarscope_stream_errors_total counter",
            f"radarscope_stream_errors_total {c['stream_errors']}",
            "# HELP radarscope_recording 1 while a recording runs.", "# TYPE radarscope_recording gauge",
            f"radarscope_recording {int(engine.recorder.active)}",
            "# HELP radarscope_archive_writing 1 while the continuous archive writes a segment.", "# TYPE radarscope_archive_writing gauge",
            f"radarscope_archive_writing {int(bool(engine.archive and engine.archive.path))}",
            "# HELP radarscope_archive_removed_total Segments removed by the retention limits.",
            "# TYPE radarscope_archive_removed_total counter",
            f"radarscope_archive_removed_total {engine.archive.removed if engine.archive else 0}",
            "# HELP radarscope_journal_events_total Activity journal entries since the service started.",
            "# TYPE radarscope_journal_events_total counter",
            *[f'radarscope_journal_events_total{{kind="{k}"}} {n}' for k, n in engine.journal.counts.items()],
            "# HELP radarscope_database_connected 1 while the database sink holds a connection (0 also when no database is configured).",
            "# TYPE radarscope_database_connected gauge",
            f"radarscope_database_connected {int(bool(engine.sink and engine.sink.connected))}",
            "# HELP radarscope_database_lag_events Journal entries that the database does not hold yet.",
            "# TYPE radarscope_database_lag_events gauge",
            f"radarscope_database_lag_events {(engine.sink.status()['lag_events'] or 0) if engine.sink else 0}",
            "# HELP radarscope_database_errors_total Failed tries of the database sink.", "# TYPE radarscope_database_errors_total counter",
            f"radarscope_database_errors_total {engine.sink.errors if engine.sink else 0}",
            "# HELP radarscope_scene 1 for the scene the classifier reports on the live sensor.", "# TYPE radarscope_scene gauge",
        ]
        now = last.scene if last and live and st["up"] else None
        lines += [f'radarscope_scene{{scene="{s}"}} {int(s == now)}' for s in SCENES]
        lines += ["# HELP radarscope_targets Classified targets on the live sensor.", "# TYPE radarscope_targets gauge"]
        for kind in ("moving", "still"):
            n = sum(1 for t in last.targets if t.kind == kind) if last and live and st["up"] else 0
            lines.append(f'radarscope_targets{{kind="{kind}"}} {n}')
        if engine.rotor is not None:
            r = engine.rotor.state
            lines += [
                "# HELP radarscope_rotor_connected 1 while the rotor's link is open.", "# TYPE radarscope_rotor_connected gauge",
                f"radarscope_rotor_connected {int(r['connected'])}",
                "# HELP radarscope_rotor_homed 1 while the rotor knows its angle.", "# TYPE radarscope_rotor_homed gauge",
                f"radarscope_rotor_homed {int(r['homed'])}",
                "# HELP radarscope_rotor_moving 1 while the rotor turns.", "# TYPE radarscope_rotor_moving gauge",
                f"radarscope_rotor_moving {int(engine.rotor.pose()['moving'])}",
                "# HELP radarscope_rotor_deg The rotor's angle (firmware degrees; NaN when unknown).", "# TYPE radarscope_rotor_deg gauge",
                f"radarscope_rotor_deg {r['deg'] if r['deg'] is not None else 'NaN'}",
            ]
            for key in ("moves", "homes", "errors", "connects"):
                lines += [f"# HELP radarscope_rotor_{key}_total Rotor {key} since the service started.",
                          f"# TYPE radarscope_rotor_{key}_total counter", f"radarscope_rotor_{key}_total {engine.rotor.counters[key]}"]
        return "\n".join(lines) + "\n"

    @app.get("/api/status")
    async def status() -> dict:
        last = engine.last
        return {
            **engine.public_status(),
            "scene": last.scene if last else None,
            "ready": last.ready if last else False,
            "lost_frames": last.lost_frames if last else None,
            "targets": [asdict(t) for t in last.targets] if last else [],
        }

    @app.get("/api/system")
    async def system() -> dict:
        name = engine.status["profile"]
        prof = engine.profiles[name]
        return {
            "version": __version__,
            "token_required": bool(token),
            "status": engine.public_status(),
            "counters": dict(engine.counters),
            "profiles": [{"name": n, "title": PACKAGED.get(n, n)} for n in engine.profiles],
            "profile": {"name": name, "text": prof.text, "range_bin_m": round(prof.range_bin_m, 4),
                        "frame_period_s": prof.frame_period_s, "n_range_bins": prof.n_range_bins,
                        "max_range_m": round(prof.range_bin_m * prof.n_range_bins, 2), "derived": prof.derived()},
            "settings": asdict(engine.settings),
            "recording_dir": str(rec_dir),
            "archive": await asyncio.to_thread(engine.archive.info) if engine.archive else {"enabled": False},
            "rotor": engine.rotor.info() if engine.rotor is not None else {"enabled": False},
        }

    @app.post("/api/live", dependencies=[Depends(writer)])
    async def live(body: LiveRequest) -> dict:
        if body.profile not in engine.profiles:
            raise HTTPException(404, "no such profile")
        if engine.recorder.active:
            raise HTTPException(409, "stop the recording first")
        engine.request_live(body.profile)
        return {"profile": body.profile}

    @app.post("/api/record/start", dependencies=[Depends(writer)])
    async def record_start(body: RecordStart) -> dict:
        if engine.recorder.active:
            raise HTTPException(409, "a recording is already running")
        if not engine.status["up"] or engine.status["mode"] != "live":
            raise HTTPException(409, "recording needs the live sensor")
        return {"file": engine.start_recording(body.label, body.note).name}

    @app.post("/api/record/stop", dependencies=[Depends(writer)])
    async def record_stop() -> dict:
        if not engine.recorder.active:
            raise HTTPException(409, "no recording is running")
        meta = engine.recorder.stop()
        return {k: v for k, v in meta.items() if k != "profile"}

    @app.get("/api/recordings")
    async def recordings() -> list[dict]:
        active = active_recording()
        out = []
        for p in sorted(rec_dir.glob("*.bin"), reverse=True):
            if p.name == active:
                continue
            out.append(listed(p))
        return out

    @app.get("/api/archive")
    async def archive(limit: int = 48) -> dict:
        """The continuous archive: its limits, its size and the newest closed segments."""
        arc = engine.archive
        if arc is None:
            return {"enabled": False, "segments": 0, "bytes": 0, "items": []}

        def read() -> dict:
            closed = [p for p in arc.segments() if p != arc.path]
            return {**arc.info(), "items": [listed(p) for p in reversed(closed[-max(0, min(limit, 1000)):] if limit else [])]}

        return await asyncio.to_thread(read)

    @app.get("/api/recordings/{name}/analysis")
    async def analysis(name: str) -> dict:
        return await asyncio.to_thread(analyze_recording, recording(name), engine.profiles, engine.settings)

    @app.get("/api/recordings/{name}/file")
    async def download(name: str) -> FileResponse:
        p = recording(name)
        return FileResponse(p, filename=p.name, media_type="application/octet-stream")

    @app.post("/api/recordings/{name}/replay", dependencies=[Depends(writer)])
    async def replay(name: str) -> dict:
        if engine.recorder.active:
            raise HTTPException(409, "stop the recording first")
        p = recording(name)
        engine.request_replay(p, recording_profile(p, engine.profiles))
        return {"replay": p.name}

    @app.delete("/api/recordings/{name}", dependencies=[Depends(writer)])
    async def delete(name: str) -> dict:
        p = recording(name)
        if p.name == active_recording() or (engine.archive is not None and p == engine.archive.path):
            raise HTTPException(409, "this recording is running")
        if engine.status["mode"] == "replay" and engine.status["replay_file"] == p.name:
            raise HTTPException(409, "this recording is playing; go back to the live sensor first")
        p.with_suffix(".json").unlink(missing_ok=True)
        p.unlink()
        return {"deleted": p.name}

    @app.get("/api/room")
    async def room() -> dict:
        snap = await asyncio.to_thread(engine.room.snapshot)
        snap["annotations"] = engine.annotations.items
        return snap

    @app.post("/api/room/reset", dependencies=[Depends(writer)])
    async def room_reset() -> dict:
        engine.reset_room()  # the names people gave to places stay
        return {"frames": 0}

    @app.post("/api/room/annotations", dependencies=[Depends(writer)])
    async def annotate(body: Annotation) -> dict:
        return engine.annotations.add(body.label, body.x, body.y, body.z)

    @app.delete("/api/room/annotations/{item_id}", dependencies=[Depends(writer)])
    async def unannotate(item_id: int) -> dict:
        if not engine.annotations.remove(item_id):
            raise HTTPException(404, "no such name")
        return {"deleted": item_id}

    # -- the 3D scan of the room and the radar's pose in it -----------------------------------

    @app.get("/api/scene")
    async def scene_info() -> dict:
        return engine.scene.info()

    @app.get("/api/scene/mesh")
    async def scene_mesh() -> Response:
        if engine.scene.mesh is None:
            raise HTTPException(404, "no scan is stored; run `radarscope scan <file>` on the service host")
        body = await asyncio.to_thread(engine.scene.mesh_json)
        return Response(body, media_type="application/json", headers={"cache-control": "no-cache"})

    @app.get("/api/scene/plan")
    async def scene_plan() -> dict:
        """The floor plan of a room plan with named parts: rooms, and the outline of each wall and piece of furniture."""
        plan = await asyncio.to_thread(engine.scene.plan)
        if plan is None:
            raise HTTPException(404, "the stored scan has no named parts; store a room plan with `radarscope scan <file>`")
        return plan

    @app.get("/api/scene/fusion")
    async def scene_fusion() -> dict:
        """The radar's room model on the room plan at the stored pose: reflectors by surface, walked and dwell cells by room."""
        def read() -> dict | None:
            return engine.scene.fusion(engine.room.snapshot())

        out = await asyncio.to_thread(read)
        if out is None:
            raise HTTPException(404, "the stored scan has no named parts; store a room plan with `radarscope scan <file>`")
        return out

    @app.put("/api/scene/parts/{name}", dependencies=[Depends(writer)])
    async def scene_part(name: str, body: PartEdit) -> dict:
        """Move, turn, rename, re-class or hide one piece of furniture of the room plan. The stored scan stays as it is."""
        try:
            return await asyncio.to_thread(engine.scene.edit_part, name, body.model_dump(exclude_none=True))
        except KeyError:
            raise HTTPException(404, "no such piece of furniture in the room plan") from None

    @app.delete("/api/scene/parts/{name}", dependencies=[Depends(writer)])
    async def scene_part_reset(name: str) -> dict:
        try:
            return await asyncio.to_thread(engine.scene.edit_part, name, None)
        except KeyError:
            raise HTTPException(404, "no such piece of furniture in the room plan") from None

    # -- the activity journal -------------------------------------------------------------------

    @app.get("/api/activity")
    async def activity(limit: int = 100, since: float | None = None, kinds: str | None = None, lines: bool = False) -> dict:
        """The newest entries of the activity journal first. ``kinds``: a comma list. ``lines``: include the floor line of each path."""
        want = {k for k in (kinds or "").split(",") if k} or None
        j = engine.journal
        return {"events": j.events(max(1, min(limit, 5000)), since, want, lines), "counts": j.counts, "write_errors": j.write_errors,
                "directory": str(j.directory) if j.directory else None,
                "database": engine.sink.status() if engine.sink is not None else None}

    @app.get("/api/activity/summary")
    async def activity_summary(hours: float = 24.0) -> dict:
        """Stay time per place and paths between places over the last hours, from the journal entries in memory."""
        return engine.journal.summary(max(0.1, min(hours, 24 * 30)), engine.activity.open_stays())

    @app.put("/api/scene/pose", dependencies=[Depends(writer)])
    async def scene_pose(body: PoseModel) -> dict:
        engine.scene.set_pose(Pose(**body.model_dump()))
        return engine.scene.info()["pose"]

    # -- service API v1: send a configuration, receive a stream -------------------------------

    def problem(status: int, title: str, detail: str, **extra: object) -> JSONResponse:
        """RFC 9457 problem details."""
        return JSONResponse({"type": "about:blank", "title": title, "status": status, "detail": detail, **extra},
                            status_code=status, media_type="application/problem+json")

    def resolve(body: ConfigRequest) -> tuple[str, Profile, dict, list[str]]:
        """The (name, profile, origin, notes) a request means. Raises ProfileError with every reason."""
        given = [k for k in ("profile", "spec", "cfg") if getattr(body, k) is not None]
        if len(given) != 1:
            raise ProfileError("give exactly one of: profile (a packaged name), spec (what you need), cfg (raw radar commands)")
        if body.profile is not None:
            if body.profile not in PACKAGED:
                raise ProfileError(f"no packaged profile {body.profile!r}; known: {sorted(PACKAGED)}")
            return body.profile, engine.profiles[body.profile], {"origin": "packaged", "title": PACKAGED[body.profile]}, []
        if body.spec is not None:
            spec = Spec(**body.spec.model_dump())
            prof, notes = design(spec)
            return "designed", prof, {"origin": "designed", "title": "Designed from a request", "spec": asdict(spec), "notes": notes}, notes
        return "raw", parse_profile(body.cfg or ""), {"origin": "raw", "title": "Raw commands from a client"}, []

    def described(name: str, prof: Profile, origin: dict) -> dict:
        return {"id": prof.config_id, "name": name, **origin, "cfg": prof.text, "derived": prof.derived()}

    @app.get("/api/v1/capabilities")
    async def capabilities() -> dict:
        return {
            "service": "radarscope", "version": __version__, "api": "v1",
            "device": {"sensor": "TI IWR6843 (out-of-box demo, mmWave SDK 3.5)", "band_ghz": [60, 64], "tx": 3, "rx": 4,
                       "finest_range_bin_m": 0.044, "max_adc_msps": 12.5, "field_of_view_deg": {"azimuth": 120, "elevation": 80},
                       "angular_resolution_deg": {"azimuth": 15, "elevation": 58}, "uart_bytes_per_s": 92160},
            "spec": {"defaults": asdict(Spec()), "fields": SpecModel.model_json_schema()["properties"]},
            "profiles": [{"name": n, "title": t, "derived": engine.profiles[n].derived()} for n, t in PACKAGED.items()],
            "events": {"types": list(TYPES), "default_types": sorted(parse_types(None)), "envelope": "CloudEvents 1.0, structured JSON",
                       "transports": {"sse": "/api/v1/events", "websocket": "/api/v1/ws"}, "description": "/api/v1/asyncapi.json"},
            "labels": {"scenes": list(SCENES),
                       "people": "tracks that are not shadows + still targets and parked places that no track is near; "
                                 "not validated against a head count",
                       "repeat_per_min": "rate of a repeating slow motion; a candidate for breathing, not confirmed"},
            "token_required": bool(token),
            "rotor": {"enabled": engine.rotor is not None, "limit_deg": LIMIT_DEG, "modes": list(MODES), "orders": list(ORDERS),
                      "schedule_fields": ScheduleModel.model_json_schema()["properties"],
                      "min_dwell_s": engine.settings.min_window_s, "control": "/api/v1/rotor"},
        }

    @app.get("/api/v1/config")
    async def config_get() -> JSONResponse:
        cfg = engine.config()
        return JSONResponse(cfg, headers={"etag": f'"{cfg["id"]}"'})

    @app.post("/api/v1/config/validate")
    async def config_validate(body: ConfigRequest) -> dict:
        """Check a configuration without touching the radar. Always answers 200."""
        try:
            name, prof, origin, notes = resolve(body)
        except ProfileError as e:
            return {"valid": False, "problems": str(e).split("; "), "notes": [], "config": None}
        return {"valid": True, "problems": [], "notes": notes, "config": described(name, prof, origin)}

    @app.put("/api/v1/config", dependencies=[Depends(writer)])
    async def config_put(body: ConfigRequest, if_match: str | None = Header(default=None)) -> JSONResponse:
        """Apply a configuration. The sensor restarts (about 3 s); the stream stays open and sends a new config event."""
        if if_match is not None and if_match.strip('"') != engine.config()["id"]:
            return problem(412, "Precondition failed", "the configuration changed since you read it; read it again")
        if engine.recorder.active:
            return problem(409, "Recording in progress", "stop the recording before you change the configuration")
        try:
            name, prof, origin, _ = resolve(body)
        except ProfileError as e:
            return problem(422, "Configuration refused", "the radar would not run this configuration", problems=str(e).split("; "))
        engine.apply_profile(name, prof, origin)
        return JSONResponse(described(name, prof, origin), status_code=202, headers={"etag": f'"{prof.config_id}"'})

    @app.get("/api/v1/labels")
    async def labels_get() -> JSONResponse:
        """The newest labels event, for a client that polls."""
        ev = engine.bus.latest("labels")
        return JSONResponse(ev) if ev else problem(503, "No labels yet", "no frame was classified since the service started")

    # -- rotor: read its state, change its schedule, move it ---------------------------------------

    def no_rotor() -> JSONResponse:
        return problem(404, "No rotor", "this service runs without a rotor ([rotor] enabled = false in its configuration)")

    def rotor_problem(e: RotorError) -> JSONResponse:
        extra = {"problems": e.detail.split("; ")} if e.status == 422 else {}
        return problem(e.status, e.title, e.detail, **extra)

    def with_etag(body: dict, status: int = 200) -> JSONResponse:
        return JSONResponse(body, status_code=status, headers={"etag": f'"{body["schedule_etag"]}"'})

    @app.get("/api/v1/rotor")
    async def rotor_get() -> JSONResponse:
        """State, pose, schedule (with its ETag) and counters."""
        return with_etag(engine.rotor.info()) if engine.rotor is not None else no_rotor()

    @app.put("/api/v1/rotor/schedule", dependencies=[Depends(writer)])
    async def rotor_schedule_put(body: ScheduleModel, if_match: str | None = Header(default=None)) -> JSONResponse:
        """Replace the schedule. It is kept on disk and wins over the config file until DELETE."""
        if engine.rotor is None:
            return no_rotor()
        if if_match is not None and if_match.strip('"') != engine.rotor.schedule.etag():
            return problem(412, "Precondition failed", "the schedule changed since you read it; read it again")
        try:
            return with_etag(engine.rotor.set_schedule(Schedule.from_dict(body.model_dump())))
        except RotorError as e:
            return rotor_problem(e)

    @app.delete("/api/v1/rotor/schedule", dependencies=[Depends(writer)])
    async def rotor_schedule_delete() -> JSONResponse:
        """Back to the schedule of the config file."""
        return with_etag(engine.rotor.reset_schedule()) if engine.rotor is not None else no_rotor()

    @app.post("/api/v1/rotor/home", dependencies=[Depends(writer)])
    async def rotor_home() -> JSONResponse:
        """Start homing (202). A running tour starts again from home once homing ends. Follow the rotor events."""
        if engine.rotor is None:
            return no_rotor()
        try:
            return with_etag(engine.rotor.request_home(), 202)
        except RotorError as e:
            return rotor_problem(e)

    @app.post("/api/v1/rotor/goto", dependencies=[Depends(writer)])
    async def rotor_goto(body: GotoRequest) -> JSONResponse:
        """Start a move (202). The schedule switches to manual, so a tour does not take the rotor back."""
        if engine.rotor is None:
            return no_rotor()
        try:
            return with_etag(engine.rotor.request_goto(body.deg), 202)
        except RotorError as e:
            return rotor_problem(e)

    @app.post("/api/v1/rotor/stop", dependencies=[Depends(writer)])
    async def rotor_stop() -> JSONResponse:
        """Stop now. The schedule switches to manual."""
        return with_etag(await engine.rotor.request_stop()) if engine.rotor is not None else no_rotor()

    @app.get("/api/v1/asyncapi.json")
    async def asyncapi_doc() -> dict:
        return asyncapi.document()

    @app.get("/api/v1/stats")
    async def stats() -> dict:
        last = engine.last
        return {"events": {"sequence": engine.bus.sequence, "emitted": engine.bus.emitted, "dropped": engine.bus.dropped,
                           "subscribers": len(engine.bus.subscribers)},
                "service_latency": engine.latency.summary(), "radar": last.radar if last else None,
                "budget_ms": engine.profiles[engine.status["profile"]].derived()["budget_ms"]}

    def after_of(value: str | None) -> int | None:
        return int(value) if value and value.isdigit() else None

    @app.get("/api/v1/events")
    async def events(types: str | None = None, after: str | None = None,
                     last_event_id: str | None = Header(default=None)) -> Response:
        """Server-Sent Events. ``event`` is the short type, ``id`` the sequence, ``data`` the CloudEvent."""
        try:
            want = parse_types(types)
        except ValueError as e:
            return problem(400, "Unknown event type", str(e))

        async def gen() -> AsyncIterator[str]:
            sub = engine.bus.subscribe(want, after_of(last_event_id or after))
            try:
                yield "retry: 2000\n\n"
                while True:
                    try:
                        ev = await asyncio.wait_for(sub.queue.get(), 10.0)
                    except TimeoutError:
                        yield ": keep-alive\n\n"  # proxies close a silent connection
                        continue
                    kind = ev["type"].split(".")[2]
                    yield f"id: {ev['sequence']}\nevent: {kind}\ndata: {json.dumps(ev, separators=(',', ':'))}\n\n"
            finally:
                engine.bus.unsubscribe(sub)

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"cache-control": "no-cache", "x-accel-buffering": "no"})

    @app.websocket("/api/v1/ws")
    async def ws_v1(sock: WebSocket) -> None:
        try:
            want = parse_types(sock.query_params.get("types"))
        except ValueError as e:
            await sock.close(code=1008, reason=str(e)[:120])
            return
        await sock.accept()
        sub = engine.bus.subscribe(want, after_of(sock.query_params.get("after")))
        try:
            while True:
                await sock.send_text(json.dumps(await sub.queue.get(), separators=(",", ":")))
        except WebSocketDisconnect:
            pass
        finally:
            engine.bus.unsubscribe(sub)

    @app.websocket("/ws")
    async def ws(sock: WebSocket) -> None:
        await sock.accept()
        q = engine.subscribe()
        try:
            await sock.send_json(engine.hello())
            while True:
                await sock.send_json(await q.get())
        except WebSocketDisconnect:
            pass
        finally:
            engine.unsubscribe(q)

    return app
