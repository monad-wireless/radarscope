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

    [classifier]                              # any field of pipeline.Settings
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
    settings: Settings = field(default_factory=Settings)


def load_config(path: Path | None) -> Config:
    if path is None:
        return Config(token=os.environ.get("RADARSCOPE_TOKEN", ""))
    raw = tomllib.loads(path.read_text())
    known = {"source", "profile", "server", "recording", "classifier"}
    if extra := set(raw) - known:
        raise ValueError(f"unknown config sections: {sorted(extra)}")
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
        settings=Settings(**cls),
    )
