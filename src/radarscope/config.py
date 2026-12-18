"""Service configuration: one TOML file, every key optional.

    [source]
    ssh_host  = "monad@monad-radar01.local"   # empty or absent: local serial ports
    cli_port  = "/dev/ttyUSB0"
    data_port = "/dev/ttyUSB1"
    replay    = ""                            # a recording path replaces the sensor

    [profile]
    path = ""                                 # absent: the packaged presence_5hz.cfg

    [server]
    host = "127.0.0.1"
    port = 8765
    token = ""                                # or the RADARSCOPE_TOKEN environment variable, which wins.
                                              # When set, POST and DELETE need the header X-Radarscope-Token.

    [recording]
    dir = "recordings"

    [archive]                                 # every live frame, kept in segments; off unless enabled
    enabled = false
    dir = ""                                  # empty: <recording dir>/continuous
    segment_minutes = 60                      # a segment ends at each such boundary of the UTC clock
    max_days = 30                             # the three limits: the oldest segments go while one is broken
    max_gb = 120
    min_free_gb = 20                          # free space to keep on the disk of the archive

    [database]                                # push the activity journal to PostgreSQL + MobilityDB; off without a url
    url = ""                                  # or the RADARSCOPE_DATABASE_URL environment variable, which wins.
                                              # postgresql://user:password@host:5432/dbname
    floor = ""                                # the floor of the database whose frame the room plan is in
    source = ""                               # this radar's name in the database; empty: /radarscope/<hostname>

    [classifier]                            # any field of pipeline.Settings
    motion_db = 18.0

    [rotor]                                   # a pan rotor under the radar (ESP32-C5, rotor-fw); off unless enabled
    enabled = false
    port = "/dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_XX:XX:XX:XX:XX:XX-if00"
    sign = 1                                  # +1: a + angle turns the radar counter-clockwise seen from above; check it
    mode = "manual"                           # manual | sectors: the schedule it starts with (the API can change it)
    sectors = [-60, 0, 60]
    order = "pingpong"                        # pingpong | cycle
    dwell_s = 60                              # still time at each sector; at least the pipeline's warm-up
    settle_s = 1
    cycle_every_s = 0                         # 0: tours back to back; > 0: rest at rest_deg, one tour every N s
    rest_deg = 0
    home_every_cycles = 20
    hold_while_tracking_s = 0                 # > 0: stay while a body is tracked, up to this much longer
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

from .pipeline import Settings
from .rotor import RotorSettings, Schedule
from .sources import DEFAULT_CLI_PORT, DEFAULT_DATA_PORT


@dataclass
class Config:
    ssh_host: str = ""
    cli_port: str = DEFAULT_CLI_PORT
    data_port: str = DEFAULT_DATA_PORT
    replay: str = ""
    demo: str = ""  # a directory of recordings that stands in for the radar (CLI --demo)
    profile_path: str = ""
    host: str = "127.0.0.1"
    port: int = 8765
    token: str = ""  # when set, every request that changes something must carry it
    recording_dir: str = "recordings"
    archive_enabled: bool = False
    archive_dir: str = ""
    archive_segment_minutes: float = 60.0
    archive_max_days: float = 30.0
    archive_max_gb: float = 120.0
    archive_min_free_gb: float = 20.0
    database_url: str = ""  # empty: the activity journal stays on disk only
    database_floor: str = ""
    database_source: str = ""
    settings: Settings = field(default_factory=Settings)
    rotor: RotorSettings = field(default_factory=RotorSettings)


def _rotor(raw: dict, settings: Settings) -> RotorSettings:
    sched_keys = {f.name for f in fields(Schedule)}
    if extra := set(raw) - {"enabled", "port", "sign"} - sched_keys:
        raise ValueError(f"unknown [rotor] keys: {sorted(extra)}")
    sign = float(raw.get("sign", 1))
    if sign not in (1.0, -1.0):
        raise ValueError("[rotor] sign must be 1 or -1")
    rs = RotorSettings(enabled=bool(raw.get("enabled", False)), port=str(raw.get("port", "")), sign=sign,
                       schedule=Schedule.from_dict({k: v for k, v in raw.items() if k in sched_keys}))
    if rs.enabled and not rs.port:
        raise ValueError("[rotor] enabled needs a port (a /dev/serial/by-id path)")
    if p := rs.schedule.problems(settings.min_window_s):
        raise ValueError("[rotor] " + "; ".join(p))
    return rs


def load_config(path: Path | None) -> Config:
    if path is None:
        return Config(token=os.environ.get("RADARSCOPE_TOKEN", ""), database_url=os.environ.get("RADARSCOPE_DATABASE_URL", ""))
    raw = tomllib.loads(path.read_text())
    known = {"source", "profile", "server", "recording", "archive", "classifier", "database", "rotor"}
    db = raw.get("database", {})
    if extra := set(db) - {"url", "floor", "source"}:
        raise ValueError(f"unknown [database] keys: {sorted(extra)}")
    if extra := set(raw) - known:
        raise ValueError(f"unknown config sections: {sorted(extra)}")
    arc = raw.get("archive", {})
    if extra := set(arc) - {"enabled", "dir", "segment_minutes", "max_days", "max_gb", "min_free_gb"}:
        raise ValueError(f"unknown [archive] keys: {sorted(extra)}")
    limits = {k: float(arc.get(k, d)) for k, d in (("segment_minutes", 60), ("max_days", 30), ("max_gb", 120), ("min_free_gb", 20))}
    if limits["segment_minutes"] < 1 or limits["max_days"] <= 0 or limits["max_gb"] <= 0 or limits["min_free_gb"] < 0:
        raise ValueError("[archive] needs segment_minutes >= 1, max_days > 0, max_gb > 0 and min_free_gb >= 0")
    src, srv = raw.get("source", {}), raw.get("server", {})
    names = {f.name for f in fields(Settings)}
    cls = raw.get("classifier", {})
    if extra := set(cls) - names:
        raise ValueError(f"unknown [classifier] keys: {sorted(extra)}")
    settings = Settings(**cls)
    return Config(
        ssh_host=src.get("ssh_host", ""),
        cli_port=src.get("cli_port", DEFAULT_CLI_PORT),
        data_port=src.get("data_port", DEFAULT_DATA_PORT),
        replay=src.get("replay", ""),
        profile_path=raw.get("profile", {}).get("path", ""),
        host=srv.get("host", "127.0.0.1"),
        port=int(srv.get("port", 8765)),
        token=os.environ.get("RADARSCOPE_TOKEN", srv.get("token", "")),
        recording_dir=raw.get("recording", {}).get("dir", "recordings"),
        archive_enabled=bool(arc.get("enabled", False)),
        archive_dir=arc.get("dir", ""),
        archive_segment_minutes=limits["segment_minutes"],
        archive_max_days=limits["max_days"],
        archive_max_gb=limits["max_gb"],
        archive_min_free_gb=limits["min_free_gb"],
        database_url=os.environ.get("RADARSCOPE_DATABASE_URL", db.get("url", "")),
        database_floor=db.get("floor", ""),
        database_source=db.get("source", ""),
        settings=settings,
        rotor=_rotor(raw.get("rotor", {}), settings),
    )
