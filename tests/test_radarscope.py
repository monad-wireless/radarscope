from __future__ import annotations

import asyncio
import json
from pathlib import Path

import numpy as np
import pytest
from conftest import make_packet, scene

from radarscope.engine import Engine
from radarscope.pipeline import Pipeline, Settings, Target, acf_rate, moving_points
from radarscope.profile import ProfileError, packaged_profiles, parse_profile
from radarscope.protocol import PacketError, iter_records, parse_packet
from radarscope.recorder import Recorder
from radarscope.room import RoomModel


def test_packaged_profile_numbers(profile):
    assert profile.n_range_bins == 256
    assert profile.range_bin_m == pytest.approx(0.0441, abs=2e-4)
    assert profile.frame_rate_hz == pytest.approx(5.0)
    assert profile.azimuth_heatmap and not profile.clutter_removal


def test_profile_refuses_periods_that_halt_or_overrun(profile):
    with pytest.raises(ProfileError, match="halted"):
        parse_profile(profile.text.replace("frameCfg 0 2 32 0 200 1 0", "frameCfg 0 2 32 0 20 1 0"))
    with pytest.raises(ProfileError, match="UART"):
        parse_profile(profile.text.replace("frameCfg 0 2 32 0 200 1 0", "frameCfg 0 2 32 0 100 1 0"))


def test_packet_roundtrip_and_length_check(profile):
    az = (np.arange(256 * 8).reshape(256, 8) % 100) + 1j * 7
    pts = np.array([[0.1, 2.0, 0.3, 0.81]], np.float32)
    f = parse_packet(1.5, make_packet(42, pts, az), 256)
    assert f.frame_number == 42 and f.n_points == 1
    assert f.points[0] == pytest.approx(pts[0])
    assert f.side[0, 0] == pytest.approx(15.0)
    assert np.allclose(f.azimuth, az)
    with pytest.raises(PacketError):
        parse_packet(0.0, make_packet(1, pts, az)[:-4], 256)


def test_doppler_leakage_is_not_a_mover():
    # a static return at 2.0 m reported three times, and a real mover at 1.2 m
    pts = np.array([
        [0.0, 2.0, 0.0, 0.0], [0.0, 2.0, 0.0, 0.81], [0.0, 2.0, 0.0, -0.81],
        [0.3, 1.16, 0.0, 0.81],
        [0.0, 0.26, 0.0, 0.81],  # coupling range
    ], np.float32)
    keep, moving = moving_points(pts, 0.4, 0.5, 0.1)
    assert keep.tolist() == [True, False, False, True, False]
    assert moving.tolist() == [False, False, False, True, False]


def test_acf_rate_keeps_the_fundamental_when_the_arc_is_long():
    fs, f0 = 5.0, 0.25
    t = np.arange(120) / fs
    y = np.exp(1j * 3.0 * np.sin(2 * np.pi * f0 * t))  # +-3 rad: a projection would fold this
    rate, quality = acf_rate(y, fs, 6, 40)
    assert rate == pytest.approx(15.0, abs=0.5)
    assert quality > 0.8
    assert type(rate) is float and type(quality) is float


def _run(profile, frames):
    pipe = Pipeline(profile, Settings())
    states = [pipe.push(parse_packet(i * 0.2, make_packet(i, None, z), 256)) for i, z in enumerate(frames)]
    return pipe, states


def test_breathing_reflector_is_classified_with_its_rate(profile):
    rng = np.random.default_rng(1)
    pipe, states = _run(profile, scene(profile, 150, 0.25, rng))
    last = states[-1]
    assert last.scene == "still_breathing"
    t = last.targets[0]
    assert t.kind == "still"
    assert t.range_m == pytest.approx(50 * profile.range_bin_m, abs=0.05)
    assert abs(t.azimuth_deg) < 4
    assert t.breath_per_min == pytest.approx(15.0, abs=1.0)
    json.dumps(last.to_json())  # the WebSocket sends exactly this; numpy scalars would raise


def test_static_room_is_empty(profile):
    rng = np.random.default_rng(2)
    _, states = _run(profile, scene(profile, 150, None, rng))
    assert {s.scene for s in states if s.ready} == {"empty"}


def test_moving_points_make_a_mover_and_suppress_still_targets(profile):
    rng = np.random.default_rng(3)
    frames = scene(profile, 80, 0.25, rng)
    pipe = Pipeline(profile, Settings())
    walker = np.array([[0.5, 1.5, 0.1, 0.81], [0.5, 1.6, 0.2, 0.81], [0.6, 1.5, 0.0, -0.81]], np.float32)
    for i, z in enumerate(frames):
        st = pipe.push(parse_packet(i * 0.2, make_packet(i, walker if i >= 70 else None, z), 256))
    assert st.scene == "moving"
    assert [t.kind for t in st.targets] == ["moving"]
    assert st.targets[0].x == pytest.approx(0.5, abs=0.1) and st.targets[0].y == pytest.approx(1.5, abs=0.1)


def test_lost_frames_are_counted(profile):
    rng = np.random.default_rng(4)
    frames = scene(profile, 10, None, rng)
    pipe = Pipeline(profile, Settings())
    for i, z in enumerate(frames):
        st = pipe.push(parse_packet(0.0, make_packet(i if i < 5 else i + 3, None, z), 256))
    assert st.lost_frames == 3


def test_record_then_replay_through_the_engine(profile, tmp_path: Path):
    rng = np.random.default_rng(5)
    frames = scene(profile, 100, 0.25, rng)
    rec = Recorder(tmp_path)
    path = rec.start("Seated / couch", "note", "presence_5hz", profile.text, "test")
    for i, z in enumerate(frames):
        rec.write(i * 0.2, make_packet(i, None, z), "empty", 0, None)
    meta = rec.stop()
    assert path.name.endswith("_seated-couch.bin") and meta["frames"] == 100
    assert json.loads(path.with_suffix(".json").read_text())["scenes"][0]["scene"] == "empty"
    assert sum(1 for _ in iter_records(path)) == 100

    engine = Engine({"presence_5hz": profile}, _no_sensor, Recorder(tmp_path / "out"), replay=path,
                    loop_source=False, replay_speed=0)
    q = engine.subscribe()
    asyncio.run(engine.run())
    assert engine.last is not None and engine.last.frame_number == 99
    assert engine.last.scene == "still_breathing"
    assert engine.status["up"] is False and engine.status["error"] == "source ended"
    assert engine.status["mode"] == "replay" and engine.room.frames == 0  # a replay never feeds the room model
    assert q.qsize() > 0


def _no_sensor(_profile):
    raise AssertionError("a test must not open the sensor")


def test_room_scan_profile_does_not_classify(profile):
    rng = np.random.default_rng(6)
    scan = packaged_profiles()["room_scan"]
    pipe = Pipeline(scan, Settings(), classify=False)
    walker = np.array([[0.5, 1.5, 0.1, 0.81]] * 6, np.float32)
    for i, z in enumerate(scene(profile, 70, 0.25, rng)):
        st = pipe.push(parse_packet(i * 0.2, make_packet(i, walker, z), 256))
    assert st.scene == "scan" and st.targets == []


def test_room_model_layers(profile):
    rng = np.random.default_rng(7)
    room = RoomModel(profile, Settings(), profile_name="presence_5hz")
    wall = np.array([[0.0, 2.0, 0.5, 0.0], [0.0, 2.0, 0.5, 0.81], [0.0, 2.0, 0.5, -0.81]], np.float32)  # with leakage
    walker = np.array([[1.0, 1.0, 0.0, 0.81]], np.float32)
    static = np.zeros((256, 8), complex)
    static[68] = 500  # a flat return on boresight at 68 * 4.41 cm = 3.0 m
    for i in range(60):
        noise = (rng.normal(size=(256, 8)) + 1j * rng.normal(size=(256, 8))) * 20
        pts = np.vstack([wall, walker]) if i < 10 else wall
        room.add(parse_packet(i * 0.2, make_packet(i, pts, static + noise), 256))
    snap = room.snapshot()
    json.dumps(snap)
    assert snap["frames"] == 60
    assert len(snap["reflectors"]) == 1  # the leakage copies are not reflectors
    ref = snap["reflectors"][0]
    assert (ref["x"], ref["y"], ref["z"], ref["share"]) == (0.0, 2.0, 0.5, 1.0)
    assert snap["walked"] == [[1.0, 1.0, 0.0, 10]]
    db = np.array(snap["image"]["db"])
    ri, ti = np.unravel_index(np.argmax(db), db.shape)
    assert snap["image"]["ranges"][ri] == pytest.approx(3.0, abs=0.05)
    assert abs(snap["image"]["sin"][ti]) < 0.1
    room.reset()
    assert room.snapshot()["image"] is None


def test_http_api_over_a_replay(profile, tmp_path: Path):
    from fastapi.testclient import TestClient

    from radarscope.server import create_app

    rng = np.random.default_rng(8)
    rec = Recorder(tmp_path)
    path = rec.start("api", "", "presence_5hz", profile.text, "test")
    for i, z in enumerate(scene(profile, 40, None, rng)):
        rec.write(i * 0.2, make_packet(i, None, z), "empty", 0, None)
    rec.stop()
    engine = Engine(packaged_profiles(), _no_sensor, Recorder(tmp_path), replay=path, loop_source=False, replay_speed=0)
    with TestClient(create_app(engine)) as client:
        assert client.get("/").status_code == 200
        assert client.get("/static/app.js").status_code == 200
        listing = client.get("/api/recordings").json()
        assert [r["name"] for r in listing] == [path.name] and listing[0]["frames"] == 40
        summary = client.get(f"/api/recordings/{path.name}/analysis").json()
        assert summary["frames"] == 40 and summary["profile"] == "presence_5hz"
        assert client.get(f"/api/recordings/{path.name}/file").content == path.read_bytes()
        assert client.get("/api/recordings/..%2Fsecret.bin/analysis").status_code == 404
        assert client.get("/api/recordings/nope.bin/file").status_code == 404
        system = client.get("/api/system").json()
        assert {p["name"] for p in system["profiles"]} == {"presence_5hz", "room_scan"}
        assert client.post("/api/live", json={"profile": "nope"}).status_code == 404
        assert client.post("/api/record/start", json={"label": "x"}).status_code == 409  # not live
        assert client.get("/api/room").json()["frames"] == 0
        assert system["version"] and system["token_required"] is False
        text = client.get("/metrics").text
        assert "radarscope_frames_total 40" in text and 'radarscope_scene{scene="empty"} 0' in text
        assert "radarscope_up 0" in text  # a replay is not the live sensor


def test_token_guards_changes_and_delete_removes_both_files(profile, tmp_path: Path):
    from fastapi.testclient import TestClient

    from radarscope.server import create_app

    rng = np.random.default_rng(9)
    rec = Recorder(tmp_path)
    keep = rec.start("keep", "", "presence_5hz", profile.text, "test")
    for i, z in enumerate(scene(profile, 5, None, rng)):
        rec.write(i * 0.2, make_packet(i, None, z), "empty", 0, None)
    rec.stop()
    gone = tmp_path / "20260101T000000Z_gone.bin"
    gone.write_bytes(keep.read_bytes())
    gone.with_suffix(".json").write_text("{}")
    engine = Engine(packaged_profiles(), _no_sensor, Recorder(tmp_path), replay=keep, loop_source=False, replay_speed=0)
    with TestClient(create_app(engine, token="s3cret")) as client:
        assert client.get("/api/recordings").status_code == 200  # reading stays open
        assert client.get("/api/system").json()["token_required"] is True
        assert client.delete(f"/api/recordings/{gone.name}").status_code == 401
        assert client.post("/api/room/reset", headers={"x-radarscope-token": "wrong"}).status_code == 401
        assert gone.exists()
        ok = {"x-radarscope-token": "s3cret"}
        assert client.delete(f"/api/recordings/{gone.name}", headers=ok).json() == {"deleted": gone.name}
        assert not gone.exists() and not gone.with_suffix(".json").exists()
        assert client.delete(f"/api/recordings/{gone.name}", headers=ok).status_code == 404
        assert client.post("/api/record/start", json={"label": ""}, headers=ok).status_code == 422
        assert keep.exists()


def test_mover_gets_a_trail_and_a_body_and_a_still_target_gets_dwell(profile):
    rng = np.random.default_rng(10)
    frames = scene(profile, 140, 0.25, rng)
    pipe = Pipeline(profile, Settings())
    dwell = []
    for i, z in enumerate(frames):
        pts = None
        if i >= 110:  # a walker crosses from x = -1 to x = +1 at y = 1.5 m
            cx = -1.0 + 2.0 * (i - 110) / 30
            pts = np.array([[cx, 1.5, zz, 0.81] for zz in (-0.6, -0.3, 0.0, 0.3, 0.6)], np.float32)
        st = pipe.push(parse_packet(i * 0.2, make_packet(i, pts, z), 256))
        if i < 110 and st.maps is not None and st.targets:
            dwell.append(st.targets[0].dwell_s)
        if st.maps is not None:
            assert len(st.maps["range_activity"]) == len(pipe.ranges)
    assert dwell == sorted(dwell) and dwell[-1] - dwell[0] == pytest.approx(len(dwell) - 1)  # one second per update
    mover = st.targets[0]
    assert mover.kind == "moving" and len(mover.trail) >= 10
    assert mover.trail[0][0] < mover.trail[-1][0] and mover.trail[-1][0] == pytest.approx(mover.x)
    assert mover.z_lo < -0.3 and mover.z_hi > 0.3 and mover.dwell_s is None
    json.dumps(st.to_json())


def test_room_model_survives_a_restart_and_finds_a_ceiling(profile, tmp_path: Path):
    room = RoomModel(profile, Settings(), profile_name="presence_5hz")
    up = np.array([[0.0, 0.35, 1.97, 0.0]], np.float32)  # 2.0 m away, 80 deg up
    still = [Target("still", 2.0, 0.0, 0.0, 2.0, None, 30.0)]
    static = np.full((256, 8), 100 + 0j)
    for i in range(60):
        room.add(parse_packet(i * 0.2, make_packet(i, up, static), 256), still)
    snap = room.snapshot()
    assert snap["ceiling"]["height_m"] == pytest.approx(2.0, abs=0.02)
    assert snap["dwell"] == [[0.0, 2.0, 12]]
    ref = snap["reflectors"][0]
    assert ref["el_deg"] == pytest.approx(80, abs=1) and ref["range_m"] == pytest.approx(2.0, abs=0.01)

    path = tmp_path / "room.npz"
    room.save(path)
    again = RoomModel(profile, Settings(), profile_name="presence_5hz")
    assert again.load(path) and again.frames == 60
    assert again.snapshot()["ceiling"] == snap["ceiling"] and again.snapshot()["dwell"] == snap["dwell"]
    other = RoomModel(profile, Settings(r_max_m=4.0), profile_name="presence_5hz")
    assert not other.load(path) and other.frames == 0  # another geometry: the file is ignored, not misread
    path.write_bytes(b"not a model")
    assert not again.load(path) and again.frames == 0


def test_demo_source_loops_as_the_sensor_and_names_are_kept(profile, tmp_path: Path):
    from fastapi.testclient import TestClient

    from radarscope.server import create_app
    from radarscope.sources import DemoSource, SourceError, demo_recording

    rng = np.random.default_rng(11)
    rec = Recorder(tmp_path)
    path = rec.start("demo", "", "presence_5hz", profile.text, "test")
    for i, z in enumerate(scene(profile, 6, None, rng)):
        rec.write(100.0 + i * 0.01, make_packet(i, None, z), "empty", 0, None)
    rec.stop()
    assert demo_recording(tmp_path, "presence_5hz") == path
    with pytest.raises(SourceError, match="room_scan"):
        demo_recording(tmp_path, "room_scan")

    async def numbers() -> list[int]:
        out = []
        async for t, pkt in DemoSource(tmp_path, "presence_5hz").records():
            assert t > 1e9  # stamped now, not with the recording's time
            out.append(parse_packet(t, pkt, 256).frame_number)
            if len(out) == 14:
                return out
        return out

    assert asyncio.run(numbers()) == list(range(1, 15))  # two loops and more, one unbroken count

    engine = Engine(packaged_profiles(), _no_sensor, Recorder(tmp_path), replay=path, loop_source=False,
                    replay_speed=0, state_dir=tmp_path / "_state")
    with TestClient(create_app(engine)) as client:
        made = client.post("/api/room/annotations", json={"label": "couch", "x": 0.2, "y": 2.3, "z": -0.4}).json()
        assert client.get("/api/room").json()["annotations"] == [made]
        assert client.post("/api/room/annotations", json={"label": "", "x": 0, "y": 0, "z": 0}).status_code == 422
        assert client.post("/api/room/reset").json() == {"frames": 0}
        assert client.get("/api/room").json()["annotations"] == [made]  # a reset keeps the names
    fresh = Engine(packaged_profiles(), _no_sensor, Recorder(tmp_path), replay=path, loop_source=False,
                   replay_speed=0, state_dir=tmp_path / "_state")
    assert fresh.annotations.items == [made]
    with TestClient(create_app(fresh)) as client:
        assert client.delete(f"/api/room/annotations/{made['id']}").json() == {"deleted": made["id"]}
        assert client.delete(f"/api/room/annotations/{made['id']}").status_code == 404


def test_token_from_the_environment_wins(tmp_path: Path, monkeypatch):
    from radarscope.config import load_config

    cfg = tmp_path / "c.toml"
    cfg.write_text('[server]\ntoken = "file"\n')
    assert load_config(cfg).token == "file"
    monkeypatch.setenv("RADARSCOPE_TOKEN", "env")
    assert load_config(cfg).token == "env" and load_config(None).token == "env"
