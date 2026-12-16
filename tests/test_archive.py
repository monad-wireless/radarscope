from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import numpy as np
import pytest
from conftest import make_packet, scene

from radarscope.archive import Archive
from radarscope.config import load_config
from radarscope.engine import Engine
from radarscope.protocol import iter_records
from radarscope.recorder import Recorder

T0 = 1_800_000_000.0  # a multiple of 10 and of 3600: a segment boundary in every test below


def _write(arc: Archive, t: float, cfg: str = "c1", pkt: bytes = b"x" * 100) -> bool:
    return arc.write(t, pkt, "empty", 0, "presence_8hz", cfg, "profile text", "test")


def test_archive_rotates_on_the_clock_and_on_a_new_configuration(tmp_path: Path):
    arc = Archive(tmp_path / "continuous", segment_s=10)
    assert [_write(arc, T0 + s) for s in (1, 2, 9.9, 10, 11)] == [True, False, False, True, False]
    assert _write(arc, T0 + 12, cfg="c2") and not _write(arc, T0 + 13, cfg="c2")
    first = arc.segments()[0]
    side = json.loads(first.with_suffix(".json").read_text())  # a closed segment: counts and the stop time
    assert side["frames"] == 3 and side["continuous"] and side["profile"] == "profile text" and "stopped_unix" in side
    assert [round(t - T0, 1) for t, _ in iter_records(first)] == [1.0, 2.0, 9.9]
    running = arc.path
    assert running is not None and "stopped_unix" not in json.loads(running.with_suffix(".json").read_text())
    arc.close()
    assert arc.path is None and len(arc.segments()) == 3 and arc.info()["bytes"] == 7 * (12 + 100)
    arc.close()  # a second close does nothing


def test_archive_removes_the_oldest_segments_by_age_and_by_size(tmp_path: Path):
    arc = Archive(tmp_path, segment_s=10, max_age_s=100, max_bytes=1e12, min_free_bytes=0)
    for i in range(5):
        _write(arc, T0 + 10 * i, pkt=b"x" * 1000)
    names = [p.name for p in arc.segments()]
    for i, p in enumerate(arc.segments()):
        os.utime(p, (T0 + 10 * i, T0 + 10 * i))
    (tmp_path / "notes.txt").write_text("not a segment")
    assert arc.prune(now=T0 + 115) == names[:2]  # older than 100 s; the third is 95 s old
    arc.max_bytes = 2000  # two closed segments of 1012 bytes remain (the running one is still in the buffer): one must go
    assert arc.prune(now=T0 + 115) == names[2:3]
    assert arc.path is not None and arc.path.name == names[4]  # the running segment is never a candidate
    arc.max_bytes = 1
    assert arc.prune(now=T0 + 115) == names[3:4] and [p.name for p in arc.segments()] == names[4:]
    assert not (tmp_path / names[0]).with_suffix(".json").exists() and (tmp_path / "notes.txt").exists()
    assert arc.removed == 4 and arc.info()["removed"] == 4
    arc.close()


def test_archive_write_error_does_not_raise_and_retries_in_the_next_segment(tmp_path: Path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    arc = Archive(blocker / "continuous", segment_s=10)  # the directory cannot exist
    assert not _write(arc, T0 + 1) and arc.error and not _write(arc, T0 + 2)
    arc.directory = tmp_path / "ok"
    assert not _write(arc, T0 + 3)  # the same segment: no second attempt
    assert _write(arc, T0 + 10) and arc.error is None
    arc.close()


class _Sensor:
    name = "serial:test"

    def __init__(self, packets: list[tuple[float, bytes]]) -> None:
        self.packets = packets

    async def records(self):  # noqa: ANN201
        for item in self.packets:
            yield item


def test_engine_archives_the_live_stream_and_the_api_lists_it(profile, tmp_path: Path):
    from fastapi.testclient import TestClient

    from radarscope.server import create_app

    frame = scene(profile, 1, None, np.random.default_rng(1))[0]
    packets = [(T0 + 0.2 * i, make_packet(i, None, frame)) for i in range(100)]  # 20 s: two segments of 10 s
    arc = Archive(tmp_path / "continuous", segment_s=10, min_free_bytes=0)  # the test disk may have less than the default free
    engine = Engine({"presence_5hz": profile}, lambda p: _Sensor(packets), Recorder(tmp_path), profile_name="presence_5hz",
                    loop_source=False, defer_still=False, archive=arc)
    asyncio.run(engine.run())
    segs = arc.segments()
    assert engine.status["error"] == "source ended" and engine.counters["frames"] == 100, (engine.status, engine.counters)
    assert arc.error is None
    assert len(segs) == 2 and arc.path is None  # the engine closed the last segment when the stream ended
    assert [len(list(iter_records(p))) for p in segs] == [50, 50]
    assert list(iter_records(segs[1]))[0][1] == packets[50][1]
    assert json.loads(segs[0].with_suffix(".json").read_text())["profile_name"] == "presence_5hz"

    viewer = Engine({"presence_5hz": profile}, lambda p: _Sensor([]), Recorder(tmp_path), replay=segs[0], loop_source=False,
                    replay_speed=0, archive=arc)
    with TestClient(create_app(viewer, token="t")) as client:
        a = client.get("/api/archive").json()
        assert a["enabled"] and a["segments"] == 2 and [i["frames"] for i in a["items"]] == [50, 50]
        assert a["items"][0]["name"] == segs[1].name and client.get("/api/archive?limit=1").json()["items"][0]["name"] == segs[1].name
        assert client.get("/api/system").json()["archive"]["segments"] == 2
        assert client.get("/api/recordings").json() == []  # the archive is not in the list of recordings
        assert client.get(f"/api/recordings/{segs[1].name}/file").content == segs[1].read_bytes()
        assert client.delete(f"/api/recordings/{segs[1].name}").status_code == 401
        assert client.delete(f"/api/recordings/{segs[1].name}", headers={"x-radarscope-token": "t"}).status_code == 200
        assert "radarscope_archive_writing 0" in client.get("/metrics").text
    assert [p.name for p in arc.segments()] == [segs[0].name]


def test_config_reads_the_archive_section_and_refuses_bad_limits(tmp_path: Path):
    f = tmp_path / "c.toml"
    f.write_text('[archive]\nenabled = true\nmax_days = 7\n')
    cfg = load_config(f)
    assert cfg.archive_enabled and cfg.archive_max_days == 7.0 and cfg.archive_max_gb == 120.0 and cfg.archive_dir == ""
    assert not load_config(None).archive_enabled
    f.write_text('[archive]\nmax_gb = 0\n')
    with pytest.raises(ValueError, match="max_gb > 0"):
        load_config(f)
    f.write_text('[archive]\nretention = 3\n')
    with pytest.raises(ValueError, match="unknown \\[archive\\] keys"):
        load_config(f)
