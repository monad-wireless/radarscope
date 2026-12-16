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

    [classifier]                            # any field of pipeline.Settings
    motion_db = 18.0
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

from .pipeline import Settings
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
    settings: Settings = field(default_factory=Settings)


def load_config(path: Path | None) -> Config:
    if path is None:
        return Config(token=os.environ.get("RADARSCOPE_TOKEN", ""))
    raw = tomllib.loads(path.read_text())
    known = {"source", "profile", "server", "recording", "archive", "classifier"}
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
        settings=Settings(**cls),
    )
