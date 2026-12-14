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
    GET    /api/recordings/{name}/analysis the classifier's offline summary
    GET    /api/recordings/{name}/file     the raw records
    POST   /api/recordings/{name}/replay   play it through the pipeline, then return to the sensor
    DELETE /api/recordings/{name}          remove the recording and its sidecar
    GET    /api/room                       the room model and the names given to places
    POST   /api/room/reset                 empty the model of the running profile (names stay)
    POST   /api/room/annotations           {"label": "...", "x": .., "y": .., "z": ..}: name a place
    DELETE /api/room/annotations/{id}
    WS     /ws                             "hello" at each stream start, then one "frame" per radar frame

When a token is configured, every POST and DELETE needs the header ``X-Radarscope-Token``.
Reading stays open: the stream holds no credentials, and a viewer must work on a wall display.
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .analysis import analyze_recording, read_sidecar, recording_profile
from .engine import Engine
from .pipeline import SCENES
from .profile import PACKAGED

STATIC = Path(__file__).parent / "static"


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


def create_app(engine: Engine, token: str = "") -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        task = asyncio.create_task(engine.run())
        try:
            yield
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            if engine.recorder.active:
                engine.recorder.stop()
            if engine.status["mode"] == "live":
                engine.save_room()

    def writer(x_radarscope_token: str = Header(default="")) -> None:
        if token and not secrets.compare_digest(x_radarscope_token.encode(), token.encode()):
            raise HTTPException(401, "this action needs the access token")

    app = FastAPI(title="radarscope", version=__version__, lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    rec_dir = engine.recorder.directory

    def recording(name: str) -> Path:
        # only a file that the listing itself would show; never a path from the client
        for p in rec_dir.glob("*.bin"):
            if p.name == name:
                return p
        raise HTTPException(404, "no such recording")

    def active_recording() -> str | None:
        return engine.recorder.path.name if engine.recorder.active and engine.recorder.path else None

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(STATIC / "index.html", headers={"cache-control": "no-cache"})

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
            "# HELP radarscope_scene 1 for the scene the classifier reports on the live sensor.", "# TYPE radarscope_scene gauge",
        ]
        now = last.scene if last and live and st["up"] else None
        lines += [f'radarscope_scene{{scene="{s}"}} {int(s == now)}' for s in SCENES]
        lines += ["# HELP radarscope_targets Classified targets on the live sensor.", "# TYPE radarscope_targets gauge"]
        for kind in ("moving", "still"):
            n = sum(1 for t in last.targets if t.kind == kind) if last and live and st["up"] else 0
            lines.append(f'radarscope_targets{{kind="{kind}"}} {n}')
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
                        "max_range_m": round(prof.range_bin_m * prof.n_range_bins, 2)},
            "settings": asdict(engine.settings),
            "recording_dir": str(rec_dir),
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
            m = read_sidecar(p)
            dur = (m["stopped_unix"] - m["started_unix"]) if "stopped_unix" in m else None
            out.append({"name": p.name, "bytes": p.stat().st_size, "label": m.get("label"), "note": m.get("note"),
                        "started_unix": m.get("started_unix"), "seconds": round(dur, 1) if dur else None,
                        "frames": m.get("frames"), "profile": m.get("profile_name", "presence_5hz"),
                        "has_sidecar": bool(m)})
        return out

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
        if p.name == active_recording():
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
