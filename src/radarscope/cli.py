"""Command line.

    radarscope serve   [--config FILE] [--ssh HOST | --replay FILE | --demo DIR] [--host H] [--port P]
    radarscope record  --label L --seconds N [--note TEXT] [--profile NAME] [--config FILE] [--ssh HOST]
    radarscope analyze FILE [--config FILE]      classify a recording offline, print JSON
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from pathlib import Path

from . import __version__
from .analysis import analyze_recording
from .archive import GB, Archive
from .config import Config, load_config
from .engine import Engine
from .profile import DEFAULT, PACKAGED, Profile, load_profile, packaged_profiles
from .recorder import Recorder
from .sources import DemoSource, SensorSource, Source


def _config(args: argparse.Namespace) -> Config:
    cfg = load_config(Path(args.config) if args.config else None)
    if getattr(args, "ssh", None):
        cfg.ssh_host = args.ssh
    if getattr(args, "replay", None):
        cfg.replay = args.replay
    if getattr(args, "demo", None):
        cfg.demo = args.demo
    if getattr(args, "host", None):
        cfg.host = args.host
    if getattr(args, "port", None):
        cfg.port = args.port
    return cfg


def _profiles(cfg: Config) -> tuple[dict[str, Profile], str]:
    profiles = packaged_profiles()
    if cfg.profile_path:
        profiles["custom"] = load_profile(Path(cfg.profile_path))
        return profiles, "custom"
    return profiles, DEFAULT


def _engine(cfg: Config, loop_source: bool = True, profile_name: str | None = None, keep_room: bool = False) -> Engine:
    """``keep_room``: the service keeps its room models and place names in ``<recording dir>/_state``."""
    profiles, start = _profiles(cfg)

    def sensor(p: Profile) -> Source:
        if cfg.demo:  # a recording of the matching profile stands in for the radar
            return DemoSource(Path(cfg.demo), next(n for n, q in profiles.items() if q is p))
        return SensorSource(p, cfg.ssh_host, cfg.cli_port, cfg.data_port)

    return Engine(
        profiles,
        sensor,
        Recorder(Path(cfg.recording_dir)),
        cfg.settings,
        profile_name=profile_name or start,
        replay=Path(cfg.replay) if cfg.replay else None,
        loop_source=loop_source,
        # a demo keeps its own room model, so it never mixes with the real room
        state_dir=Path(cfg.recording_dir) / ("_state_demo" if cfg.demo else "_state") if keep_room else None,
        # only the service archives, and only a real sensor: a demo would archive its own recordings again
        archive=Archive(
            Path(cfg.archive_dir) if cfg.archive_dir else Path(cfg.recording_dir) / "continuous",
            segment_s=cfg.archive_segment_minutes * 60, max_age_s=cfg.archive_max_days * 86400,
            max_bytes=cfg.archive_max_gb * GB, min_free_bytes=cfg.archive_min_free_gb * GB,
        ) if keep_room and cfg.archive_enabled and not cfg.demo else None,
        # only the service pushes, and only a real sensor: a demo would push its recordings as if they happened now
        database=_database(cfg) if keep_room and cfg.database_url and not cfg.demo else None,
        # only the service turns the radar; a demo turns a rotor in memory, so the API and the app can be tried
        rotor=_rotor(cfg) if keep_room and cfg.rotor.enabled else None,
    )


def _rotor(cfg: Config):  # noqa: ANN202
    from .rotor import FakeLink, Rotor, SerialLink

    state = Path(cfg.recording_dir) / ("_state_demo" if cfg.demo else "_state") / "rotor.json"
    link = FakeLink() if cfg.demo else SerialLink(cfg.rotor.port)
    return Rotor(link, cfg.rotor, state_path=state, min_dwell_s=cfg.settings.min_window_s)


def _database(cfg: Config):  # noqa: ANN202
    import socket

    from .pgsink import PgDb

    url = cfg.database_url
    return cfg.database_source or f"/radarscope/{socket.gethostname()}", cfg.database_floor or None, lambda: PgDb.connect(url)


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from .server import create_app

    cfg = _config(args)
    uvicorn.run(create_app(_engine(cfg, keep_room=True), cfg.token), host=cfg.host, port=cfg.port, log_level="info")
    return 0


def cmd_record(args: argparse.Namespace) -> int:
    cfg = _config(args)
    engine = _engine(cfg, loop_source=False, profile_name=args.profile)

    async def go() -> dict:
        task = asyncio.create_task(engine.run())
        while not engine.status["up"]:
            if task.done():
                raise SystemExit(f"source failed: {engine.status['error']}")
            await asyncio.sleep(0.1)
        engine.start_recording(args.label, args.note)
        await asyncio.sleep(args.seconds)
        meta = engine.recorder.stop()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return meta

    meta = asyncio.run(go())
    meta.pop("profile")
    print(json.dumps(meta, indent=2))
    return 0


def cmd_analyze(args: argparse.Namespace) -> int:
    cfg = _config(args)
    profiles, _ = _profiles(cfg)
    print(json.dumps(analyze_recording(Path(args.file), profiles, cfg.settings), indent=2))
    return 0


def cmd_scan(args: argparse.Namespace) -> int:
    from .scene import Pose, Scene, convert

    cfg = _config(args)
    scene = Scene(Path(cfg.recording_dir) / "_state")
    scene.store(convert(Path(args.file), args.cell))
    if args.pose:
        x, y, z, yaw = args.pose
        scene.set_pose(Pose(x, y, z, yaw))
    print(json.dumps(Scene(scene.directory).info(), indent=2))
    print("restart the service to load the scan")
    return 0


def cmd_db_schema(_: argparse.Namespace) -> int:
    from .pgsink import SCHEMA_SQL

    print(SCHEMA_SQL.read_text(), end="")
    return 0


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(prog="radarscope", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"radarscope {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="run the service and the app")
    s.add_argument("--config")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--ssh", help="radar host, for example monad@monad-radar01.local")
    g.add_argument("--replay", help="a recording to play first instead of the sensor")
    g.add_argument("--demo", metavar="DIR", help="no radar: loop the newest recording of each profile from DIR as if it were the sensor")
    s.add_argument("--host")
    s.add_argument("--port", type=int)
    s.set_defaults(fn=cmd_serve)

    r = sub.add_parser("record", help="record the sensor for a fixed time, no app")
    r.add_argument("--config")
    r.add_argument("--ssh")
    r.add_argument("--profile", choices=sorted(PACKAGED), default=None)
    r.add_argument("--label", required=True)
    r.add_argument("--note", default="")
    r.add_argument("--seconds", type=float, required=True)
    r.set_defaults(fn=cmd_record)

    a = sub.add_parser("analyze", help="classify a recording offline")
    a.add_argument("file")
    a.add_argument("--config")
    a.set_defaults(fn=cmd_analyze)

    c = sub.add_parser("scan", help="store a 3D scan of the room (GLB, OBJ, PLY) as the background of the 3D views")
    c.add_argument("file")
    c.add_argument("--config")
    c.add_argument("--cell", type=float, default=0.05, help="size of one mesh cell in metres (default 0.05)")
    c.add_argument("--pose", type=float, nargs=4, metavar=("X", "Y", "Z", "YAW"),
                   help="the radar in the scan frame (metres, Z up; a glTF point x y z is x -z y) and its yaw in degrees")
    c.set_defaults(fn=cmd_scan)

    d = sub.add_parser("db-schema", help="print the SQL of the tables that the database sink writes to")
    d.set_defaults(fn=cmd_db_schema)

    args = ap.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
