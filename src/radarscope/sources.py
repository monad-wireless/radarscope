"""Where records come from: the sensor (local serial ports or over SSH) or a recording.

Sensor sources run ``reader.py`` as a child process and read its stdout. Locally the
child is this interpreter; remotely the script is piped to ``ssh <host> python3 -u -``,
so the radar host needs only Python and pyserial.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import struct
import sys
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Protocol

from .profile import Profile
from .protocol import RECORD, iter_records

log = logging.getLogger("radarscope.source")

DEFAULT_CLI_PORT = "/dev/ttyUSB0"
DEFAULT_DATA_PORT = "/dev/ttyUSB1"


class SourceError(RuntimeError):
    pass


class Source(Protocol):
    name: str

    def records(self) -> AsyncIterator[tuple[float, bytes]]: ...


@dataclass
class SensorSource:
    """The live sensor. ``ssh_host`` empty means the serial ports are on this machine."""

    profile: Profile
    ssh_host: str = ""
    cli_port: str = DEFAULT_CLI_PORT
    data_port: str = DEFAULT_DATA_PORT

    @property
    def name(self) -> str:
        return f"ssh://{self.ssh_host}" if self.ssh_host else f"serial:{self.data_port}"

    async def records(self) -> AsyncIterator[tuple[float, bytes]]:
        script = resources.files("radarscope").joinpath("reader.py").read_bytes()
        args = [base64.b64encode(self.profile.text.encode()).decode(), self.cli_port, self.data_port]
        if self.ssh_host:
            cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", self.ssh_host, "python3", "-u", "-", *args]
        else:
            cmd = [sys.executable, "-u", "-", *args]
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        assert proc.stdin and proc.stdout and proc.stderr
        proc.stdin.write(script)
        await proc.stdin.drain()
        proc.stdin.close()
        errors: list[str] = []

        async def pump_stderr() -> None:
            async for raw in proc.stderr:  # type: ignore[union-attr]
                line = raw.decode("utf-8", "replace").rstrip()
                errors.append(line)
                log.info("reader: %s", line)

        pump = asyncio.create_task(pump_stderr())
        try:
            while True:
                try:
                    head = await proc.stdout.readexactly(RECORD.size)
                    t, n = RECORD.unpack(head)
                    pkt = await proc.stdout.readexactly(n)
                except asyncio.IncompleteReadError:
                    await pump
                    rc = await proc.wait()
                    raise SourceError(f"reader exited with code {rc}: {' | '.join(errors[-3:]) or 'no message'}") from None
                yield t, pkt
        finally:
            if proc.returncode is None:
                proc.terminate()  # the reader sends sensorStop when its pipe closes
                try:
                    await asyncio.wait_for(proc.wait(), 8)
                except TimeoutError:
                    proc.kill()
            pump.cancel()


@dataclass
class DemoSource:
    """A recording played in an endless loop in place of the sensor: for demos and for work on the app.

    The engine treats it as the live sensor (the room model grows, recording works), so every
    packet gets the current time and a frame number that keeps counting across the loops.
    """

    directory: Path
    profile_name: str

    @property
    def name(self) -> str:
        return f"demo:{self.profile_name}"

    async def records(self) -> AsyncIterator[tuple[float, bytes]]:
        path = demo_recording(self.directory, self.profile_name)
        recs = list(iter_records(path))
        if len(recs) < 2:
            raise SourceError(f"{path.name} holds fewer than 2 frames")
        log.info("demo: looping %s (%d frames)", path.name, len(recs))
        period = max(0.01, (recs[-1][0] - recs[0][0]) / (len(recs) - 1))
        n = 0
        while True:
            for _, pkt in recs:
                n += 1
                out = bytearray(pkt)
                struct.pack_into("<I", out, 20, n)  # frameNumber in the demo header
                yield time.time(), bytes(out)
                await asyncio.sleep(period)


def demo_recording(directory: Path, profile_name: str) -> Path:
    """The newest recording in ``directory`` whose sidecar names ``profile_name``."""
    for p in sorted(directory.glob("*.bin"), reverse=True):
        side = p.with_suffix(".json")
        if side.exists() and json.loads(side.read_text()).get("profile_name", "presence_5hz") == profile_name:
            return p
    raise SourceError(f"demo: no recording made with the {profile_name} profile in {directory}")


@dataclass
class ReplaySource:
    """A recording, paced by its own timestamps (``speed`` 0 means as fast as possible)."""

    path: Path
    speed: float = 1.0

    @property
    def name(self) -> str:
        return f"replay:{self.path.name}"

    async def records(self) -> AsyncIterator[tuple[float, bytes]]:
        prev = None
        for t, pkt in iter_records(self.path):
            if self.speed > 0 and prev is not None:
                await asyncio.sleep(max(0.0, (t - prev) / self.speed))
            prev = t
            yield t, pkt
