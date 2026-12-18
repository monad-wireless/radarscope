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
    with pytest.raises(ProfileError, match="below 33"):
        parse_profile(profile.text.replace("frameCfg 0 2 32 0 200 1 0", "frameCfg 0 2 32 0 20 1 0"))
    with pytest.raises(ProfileError, match="halts the radar"):
        parse_profile(profile.text.replace("frameCfg 0 2 32 0 200 1 0", "frameCfg 0 2 32 0 100 1 0"))
    # the profile that halted the board on 2026-12-14: 19 ms chirps + 7 ms processing + 46 ms UART in 62.5 ms
    fine = packaged_profiles()["presence_8hz"]
    with pytest.raises(ProfileError, match="halts the radar"):
        parse_profile(fine.text.replace("frameCfg 0 2 64 0 125 1 0", "frameCfg 0 2 64 0 62.5 1 0")
                      .replace("guiMonitor -1 1", "guiMonitor -1 0"))
    with pytest.raises(ProfileError, match="radar cube"):
        parse_profile(profile.text.replace("frameCfg 0 2 32 0 200 1 0", "frameCfg 0 2 64 0 200 1 0"))


def test_fine_profile_numbers_and_every_packaged_profile_fits_its_frame():
    profiles = packaged_profiles()
    fine = profiles["presence_8hz"]
    assert fine.n_range_bins == 128 and fine.n_doppler == 64
    assert fine.speed_bin_ms == pytest.approx(0.1255, abs=1e-3)  # the demo reported points at 0.126 m/s steps
    assert fine.still_capable and not profiles["doppler_3hz"].still_capable and not profiles["low_latency"].still_capable
    for p in profiles.values():
        assert p.derived()["budget_ms"]["load"] <= 0.9


def test_designer_meets_a_request_and_explains_a_refusal():
    from radarscope.designer import Spec, design

    prof, notes = design(Spec())
    d = prof.derived()
    assert d["range_bins"] == 128 and d["speed_bins"] == 64 and d["frame_rate_hz"] == 8.0 and notes == []
    assert d["max_speed_ms"] == pytest.approx(4.0, abs=0.1)
    far, notes = design(Spec(max_range_m=9.0, range_resolution_m=0.1, frame_rate_hz=4, speed_resolution_ms=0.25))
    assert far.derived()["usable_range_m"] >= 9.0 and far.derived()["range_bin_m"] == pytest.approx(0.1, abs=0.01)
    with pytest.raises(ProfileError, match="halts the radar"):
        design(Spec(frame_rate_hz=20))  # the heatmap does not fit a 50 ms period
    with pytest.raises(ProfileError, match="range resolution"):
        design(Spec(max_range_m=15))
    fast, _ = design(Spec(frame_rate_hz=16, azimuth_heatmap=False, speed_resolution_ms=0.25, clutter_removal="firmware"))
    assert not fast.still_capable and fast.derived()["labels"]["tracks"]


def test_scene_decimates_keeps_a_pose_and_serves_the_mesh(profile, tmp_path: Path):
    from fastapi.testclient import TestClient

    from radarscope.scene import Pose, Scene, decimate, fit_pose, vertex_normals
    from radarscope.server import create_app

    # a wall of 2 m x 2 m at y = 3, as a grid of 1 cm triangles
    g = np.arange(0, 2.0001, 0.01)
    xx, zz = np.meshgrid(g - 1.0, g - 1.0)
    v = np.column_stack([xx.ravel(), np.full(xx.size, 3.0), zz.ravel()])
    n = len(g)
    i = (np.arange(n - 1)[:, None] * n + np.arange(n - 1)[None, :]).ravel()
    f = np.concatenate([np.column_stack([i, i + 1, i + n]), np.column_stack([i + 1, i + n + 1, i + n])])
    dv, df, dc = decimate(v, f, np.full((len(v), 3), 200.0), 0.1)
    assert len(dv) < len(v) / 50 and len(df) > 0 and dc.max() == 200 and df.max() < len(dv)
    nrm = vertex_normals(dv, df)
    assert np.abs(nrm[:, 1]).min() > 0.99  # the wall faces along y

    pose = Pose(0.5, 1.0, 0.2, 90.0)  # boresight along the scan's +X
    q = pose.to_radar(np.array([[2.5, 1.0, 0.2], [0.5, 2.0, 0.2]]))
    assert q[0] == pytest.approx([0.0, 2.0, 0.0], abs=1e-9) and q[1] == pytest.approx([-1.0, 0.0, 0.0], abs=1e-9)
    assert Pose(0, 0, 0, 0, mirror=True).to_radar(np.array([[1.0, 2.0, 0.0]]))[0] == pytest.approx([-1.0, 2.0, 0.0])

    # the wall returns where the wave meets it at a right angle: straight ahead of a radar at the origin, at 3 m
    out = fit_pose(dv, nrm, [{"range_m": 2.6, "az_deg": 0.0, "el_deg": 0.0}], Pose(0.0, 0.0, 0.0),
                   span_m=(0.0, 0.6, 0.0), step_m=0.2, yaw_span=0.0)
    assert out["score"] == 1.0 and out["pose"].y == pytest.approx(0.4, abs=0.11)

    scene = Scene(tmp_path / "_state")
    scene.store({"vertices": dv, "faces": df, "colors": dc, "normals": nrm,
                 "meta": np.array(json.dumps({"source": "wall.glb", "cell_m": 0.1, "source_vertices": len(v), "source_faces": len(f)}))})
    rec = Recorder(tmp_path)
    path = rec.start("api", "", "presence_5hz", profile.text, "test")
    rec.write(0.0, make_packet(0, None, scene_frames(profile)), "empty", 0, None)
    rec.stop()
    engine = Engine(packaged_profiles(), _no_sensor, Recorder(tmp_path), replay=path, loop_source=False, replay_speed=0,
                    state_dir=tmp_path / "_state")
    with TestClient(create_app(engine, token="t")) as client:
        info = client.get("/api/scene").json()
        assert info["present"] and info["vertices"] == len(dv) and info["pose"]["yaw_deg"] == 0.0
        mesh = client.get("/api/scene/mesh").json()
        assert len(mesh["v"]) == 3 * len(dv) and len(mesh["f"]) == 3 * len(df) and mesh["v"][1] == 3000
        assert client.get("/api/scene/plan").status_code == 404 and client.get("/api/scene/fusion").status_code == 404  # no named parts
        body = {"x": 1.0, "y": -1.3, "z": 0.05, "yaw_deg": 5.0, "mirror": False}
        assert client.put("/api/scene/pose", json=body).status_code == 401
        assert client.put("/api/scene/pose", json=body, headers={"x-radarscope-token": "t"}).json() == body
    assert Scene(tmp_path / "_state").pose == Pose(1.0, -1.3, 0.05, 5.0)
    assert Scene(None).info() == {"present": False, "pose": {"x": 0.0, "y": 0.0, "z": 0.0, "yaw_deg": 0.0, "mirror": False}}


def scene_frames(profile):
    return scene(profile, 1, None, np.random.default_rng(1))[0]


def _box(x0, y0, z0, x1, y1, z1):
    v = np.array([[x, y, z] for x in (x0, x1) for y in (y0, y1) for z in (z0, z1)], float)
    f = np.array([[0, 1, 3], [0, 3, 2], [4, 6, 7], [4, 7, 5], [0, 4, 5], [0, 5, 1],
                  [2, 3, 7], [2, 7, 6], [0, 2, 6], [0, 6, 4], [1, 5, 7], [1, 7, 3]])
    return v, f


def _join(*boxes):
    v, f, off = [], [], 0
    for bv, bf in boxes:
        v.append(bv); f.append(bf + off); off += len(bv)
    return np.concatenate(v), np.concatenate(f)


def _room_scene(directory: Path):
    """One room of 4 m x 3 m with a sofa, and the radar at (2, 2) looking along +X."""
    from radarscope.scene import Pose, Scene, build_parts

    scene_ = Scene(directory)
    scene_.store(build_parts({"Floor_Living_Room": _box(0, 0, -0.1, 4, 3, 0), "Wall_0": _box(4, 0, 0, 4.1, 3, 2.5),
                              "sofa_rect_0": _box(0.5, 0.2, 0, 2.5, 1.0, 0.8)}, "plan.obj"))
    scene_ = Scene(directory)
    scene_.set_pose(Pose(2.0, 2.0, 1.0, 90.0))
    return scene_


def test_a_person_edits_a_piece_and_the_stored_scan_stays(tmp_path: Path):
    from radarscope.scene import Scene

    scene_ = _room_scene(tmp_path)
    before = scene_.version
    moved = scene_.edit_part("sofa_rect_0", {"dx": 1.0, "yaw_deg": 90.0, "label": "couch"})
    # 2.0 m x 0.8 m about its centre (1.5, 0.6), turned a quarter, then shifted 1 m along x
    assert moved["label"] == "couch" and moved["min"][:2] == pytest.approx([2.1, -0.4], abs=1e-3)
    assert moved["max"][:2] == pytest.approx([2.9, 1.6], abs=1e-3)
    assert scene_.version != before and scene_.locate(0.0, 0.5)["room"] == "Living Room"
    assert Scene(tmp_path).plan()["parts"][2]["label"] == "couch"  # kept on disk, read at the next start
    assert scene_.edit_part("sofa_rect_0", {"hidden": True})["hidden"] and scene_.locate(-1.5, 0.5)["piece"] is None
    back = scene_.edit_part("sofa_rect_0", None)
    assert back["label"] == "sofa" and back["max"][:2] == pytest.approx([2.5, 1.0]) and not back.get("hidden")
    with pytest.raises(KeyError):
        scene_.edit_part("Wall_0", {"dx": 1.0})  # only furniture moves


def test_a_still_target_behind_a_nearer_one_is_its_echo_and_not_a_person():
    from radarscope.pipeline import mark_echoes

    def still(r: float, az: float, rate: float | None = None) -> Target:
        return Target("still", r, az, 0.0, r, None, 25.0, breath_per_min=rate)

    # what one seated person gave on 2026-12-16: a body, and two more returns behind it
    one = [still(3.57, -3.6, 19.7), still(4.72, 0.0), still(2.51, 25.9)]
    mark_echoes(one, 35.0)
    assert [t.echo for t in one] == [True, True, False]  # the nearest is the body; the far one is in the middle one's direction
    assert one[2].echo_repeat_per_min == 19.7  # the body shows no rate, its echo does: the body takes it along
    two = [still(2.0, -30.0), still(2.6, 30.0)]
    mark_echoes(two, 35.0)
    assert [t.echo for t in two] == [False, False]  # two directions: two bodies
    off = [still(2.0, 0.0), still(3.0, 0.0)]
    mark_echoes(off, 0.0)
    assert [t.echo for t in off] == [False, False]  # 0 turns the rule off


def test_activity_follows_a_walk_to_the_sofa_and_the_journal_keeps_it(tmp_path: Path):
    from radarscope.activity import Activity
    from radarscope.journal import Journal
    from radarscope.pipeline import State

    scene_ = _room_scene(tmp_path / "_state")
    act, journal = Activity(scene_), Journal(tmp_path / "events")
    got: list[dict] = []

    def frame(t: float, tracks=(), stills=(), people=0) -> None:
        got.extend(journal.append(act.update(State(t, int(t * 8), 0, "moving" if tracks else "empty", True, list(stills), [],
                                                   tracks=list(tracks), people=people))))

    t = 1000.0
    for i in range(41):  # a body walks from (3.5, 2.0) to (1.5, 1.2) in the plan: next to the sofa
        k = i / 40
        frame(t, [{"id": 1, "x": 0.8 * k, "y": 1.5 - 2.0 * k, "z_lo": -0.6, "z_hi": 0.7, "shadow": False}], people=1)
        t += 0.125
    for _ in range(8 * 20):  # then a still target holds that place for 20 s
        frame(t, stills=[Target("still", 0.94, 122.0, 0.8, -0.5, None, 24.0, breath_per_min=15.0, dwell_s=None)], people=1)
        t += 0.125
    for _ in range(8 * 90):  # then nothing
        frame(t)
        t += 0.125

    assert [e["kind"] for e in got] == ["occupied", "path", "stay_start", "stay_end", "vacant"]
    assert [e["seq"] for e in got] == [1, 2, 3, 4, 5]
    path, start, end = got[1], got[2], got[3]
    assert path["came_from"]["room"] == "Living Room" and path["came_from"]["piece"] is None and path["to"]["label"] == "sofa"
    assert path["length_m"] == pytest.approx(2.15, abs=0.2) and path["height_vs_radar_m"] == [-0.6, 0.7]
    assert path["line"][0][:2] == [3.5, 2.0]
    assert start["arrived_by"] == 1 and start["at"]["piece"] == "sofa_rect_0" and not start["at"]["on"]
    assert end["duration_s"] == pytest.approx(20.0, abs=0.3) and end["repeat_per_min"] == 15.0
    assert end["arrived_height_vs_radar_m"] == [-0.6, 0.7]
    journal.close()

    again = Journal(tmp_path / "events")  # a restart continues the numbering and still knows the day
    assert again.sequence == 5 and len(again.recent) == 5
    assert again.events(limit=2, lines=False)[0]["kind"] == "vacant" and "line" not in again.events(kinds={"path"}, lines=False)[0]
    summary = again.summary(hours=1, now=t)
    assert summary["paths"] == 1 and summary["stays"][0]["place"] == "sofa" and summary["moves"][0]["move"] == "Living Room → sofa"


def test_room_plan_keeps_named_parts_and_places_radar_data_on_them(profile, tmp_path: Path):
    from fastapi.testclient import TestClient

    from radarscope.scene import Pose, Scene, build_parts, describe_part, explain, floor_use, surface_samples
    from radarscope.server import create_app

    assert describe_part("storage_cabinet_tall2_1")["label"] == "cabinet" and describe_part("Joint_3")["kind"] == "wall"
    # one room of 4 m x 3 m, Z up: a wall with a 1 m doorway, a plain wall, a sofa
    z_up = {
        "Floor_Living_Room": _box(0, 0, -0.1, 4, 3, 0),
        "Ceiling_Living_Room_0": _box(0, 0, 2.5, 4, 3, 2.5),
        "Wall_0": _join(_box(0, 3, 0, 1.5, 3.1, 2.5), _box(2.5, 3, 0, 4, 3.1, 2.5), _box(1.5, 3, 2.0, 2.5, 3.1, 2.5)),
        "Wall_1": _box(4, 0, 0, 4.1, 3, 2.5),
        "sofa_rect_0": _box(0.5, 0.2, 0, 2.5, 1.0, 0.8),
    }
    # the file is Y up, as a room-plan export is: the converter finds that from the floor and turns it back
    y_up = {n: (np.column_stack([v[:, 0], v[:, 2], -v[:, 1]]), f) for n, (v, f) in z_up.items()}
    mesh = build_parts(y_up, "plan.obj")
    meta = json.loads(str(mesh["meta"]))
    parts = {p["name"]: p for p in meta["parts"]}
    assert meta["structured"] and [p["kind"] for p in meta["parts"]] == ["ceiling", "floor", "wall", "wall", "furniture"]
    assert parts["Ceiling_Living_Room_0"]["room"] == "Living Room" and parts["sofa_rect_0"]["room"] == "Living Room"
    assert parts["sofa_rect_0"]["max"] == pytest.approx([2.5, 1.0, 0.8]) and meta["rooms"][0]["area_m2"] == 12.0
    assert len(mesh["face_part"]) == len(mesh["faces"]) == 12 * 7

    scene_ = Scene(tmp_path / "_state")
    scene_.store(mesh)
    scene_ = Scene(tmp_path / "_state")
    pose = Pose(2.0, 2.0, 1.0, 90.0)  # boresight along +X: the plain wall is 2 m ahead
    scene_.set_pose(pose)
    plan = scene_.plan()
    door = next(p for p in plan["parts"] if p["name"] == "Wall_0")["openings"]
    assert [o["kind"] for o in door] == ["doorway"] and door[0]["width_m"] == pytest.approx(1.0, abs=0.05)
    assert next(p for p in plan["parts"] if p["name"] == "Wall_1")["openings"] == []

    refs = [{"range_m": 2.0, "az_deg": 0.0, "el_deg": 0.0}, {"range_m": 1.0, "az_deg": 0.0, "el_deg": 0.0}]
    out = explain(*surface_samples(mesh), refs, pose)
    hit, miss = out["reflectors"]
    assert hit["match"] == "surface" and meta["parts"][hit["part"]]["name"] == "Wall_1" and abs(hit["range_gap_m"]) <= 0.07
    assert miss["match"] == "none" and out["surface"] == 1 and 0 < hit["chance"] < 0.5

    # radar cells: one on free floor, one on the sofa, one beyond the wall
    use = floor_use(plan, pose, [[0.0, 1.0, 0.0, 10], [1.5, -0.5, 0.0, 30], [0.0, 5.0, 0.0, 10]], [[1.5, -0.5, 120]])
    assert use["walked"]["free"] == 0.2 and use["walked"]["furniture"] == 0.6 and use["walked"]["outside"] == 0.2
    assert use["dwell"]["furniture"] == 1.0 and use["dwell"]["by_room"] == {"Living Room": 1.0}

    rec = Recorder(tmp_path)
    path = rec.start("api", "", "presence_5hz", profile.text, "test")
    rec.write(0.0, make_packet(0, None, scene_frames(profile)), "empty", 0, None)
    rec.stop()
    engine = Engine(packaged_profiles(), _no_sensor, Recorder(tmp_path), replay=path, loop_source=False, replay_speed=0,
                    state_dir=tmp_path / "_state")
    with TestClient(create_app(engine)) as client:
        info = client.get("/api/scene").json()
        assert info["structured"] and len(info["parts"]) == 5
        # a cached old module beside a new one breaks the page: the page names its files under a build path
        import re

        src = re.search(r'src="(/static/[0-9a-f]{12}/app\.js)"', client.get("/").text)
        assert src and client.get(src.group(1)).headers["cache-control"] == "no-cache"
        assert client.get(src.group(1).replace("app.js", "vendor/three.module.min.js")).status_code == 200
        assert client.get("/static/twin.js").status_code == 200  # the plain path stays for other clients
        assert len(client.get("/api/scene/mesh").json()["p"]) == 84
        assert [r["name"] for r in client.get("/api/scene/plan").json()["rooms"]] == ["Living Room"]
        fusion = client.get("/api/scene/fusion").json()
        assert fusion["pose"]["yaw_deg"] == 90.0 and fusion["count"] == 0 and fusion["floor"]["walked"]["cells"] == 0


def test_tracker_follows_two_walkers_and_keeps_their_ids():
    from radarscope.tracker import Tracker

    rng = np.random.default_rng(4)
    trk = Tracker(0.125)
    seen: list[set[int]] = []
    for i in range(80):
        t = i * 0.125
        centres = [(-1.5 + 0.3 * t, 2.0), (-2.6, 4.0 - 0.25 * t)]  # one walks sideways, one walks toward the radar
        pts = np.concatenate([np.column_stack([rng.normal(cx, 0.12, 8), rng.normal(cy, 0.12, 8), rng.normal(0, 0.3, 8), np.full(8, 0.5)])
                              for cx, cy in centres])
        out = trk.push(pts, np.full(len(pts), 15.0))
        seen.append({t.id for t in out})
    assert seen[0] == set() and seen[-1] == {1, 2}  # confirmed after a few frames, never renumbered
    assert all(s <= {1, 2} for s in seen)
    a, b = sorted(trk.tracks, key=lambda t: t.id)
    assert a.x[0] == pytest.approx(-1.5 + 0.3 * 79 * 0.125, abs=0.25) and a.x[2] == pytest.approx(0.3, abs=0.15)
    assert b.x[1] == pytest.approx(4.0 - 0.25 * 79 * 0.125, abs=0.25) and b.x[3] == pytest.approx(-0.25, abs=0.15)
    for _ in range(20):  # both stop: no moving points, the tracks end
        out = trk.push(np.zeros((0, 4)), np.zeros(0))
    assert out == []


def test_points_only_profile_gives_tracks_doppler_and_people():
    low = packaged_profiles()["low_latency"]
    pipe = Pipeline(low, Settings())
    rng = np.random.default_rng(5)
    st = None
    for i in range(40):
        pts = np.column_stack([rng.normal(0.5, 0.1, 10), rng.normal(2.0 + 0.05 * i, 0.1, 10), rng.normal(0, 0.2, 10), np.full(10, 0.75)])
        st = pipe.push(parse_packet(i / 18, make_packet(i, pts), low.n_range_bins))
    assert st.scene == "moving" and st.people == 1 and len(st.tracks) == 1 and st.maps is None
    k = int(np.argmax(st.doppler))
    assert (k - low.n_doppler // 2) * low.speed_bin_ms == pytest.approx(0.75, abs=low.speed_bin_ms)


def test_service_api_validates_applies_and_streams(profile, tmp_path: Path):
    from fastapi.testclient import TestClient

    from radarscope.events import parse_types
    from radarscope.server import create_app

    rec = Recorder(tmp_path)
    path = rec.start("api", "", "presence_5hz", profile.text, "test")
    for i, z in enumerate(scene(profile, 20, None, np.random.default_rng(8))):
        rec.write(i * 0.2, make_packet(i, None, z), "empty", 0, None)
    rec.stop()
    engine = Engine(packaged_profiles(), _no_sensor, Recorder(tmp_path), replay=path, loop_source=False, replay_speed=0)
    with TestClient(create_app(engine)) as client:
        caps = client.get("/api/v1/capabilities").json()
        assert caps["api"] == "v1" and "labels" in caps["events"]["types"] and caps["spec"]["defaults"]["frame_rate_hz"] == 8.0
        ok = client.post("/api/v1/config/validate", json={"spec": {"frame_rate_hz": 5}}).json()
        assert ok["valid"] and ok["config"]["derived"]["frame_rate_hz"] == 5.0 and ok["config"]["origin"] == "designed"
        bad = client.post("/api/v1/config/validate", json={"spec": {"frame_rate_hz": 20}}).json()
        assert not bad["valid"] and "halts the radar" in bad["problems"][0]
        r = client.put("/api/v1/config", json={"spec": {"frame_rate_hz": 20}})
        assert r.status_code == 422 and r.headers["content-type"].startswith("application/problem+json") and r.json()["problems"]
        assert client.put("/api/v1/config", json={"profile": "presence_5hz", "cfg": "x"}).status_code == 422
        assert client.put("/api/v1/config", json={"spec": {"nope": 1}}).status_code == 422
        assert client.put("/api/v1/config", json={"profile": "low_latency"}, headers={"if-match": '"stale"'}).status_code == 412
        cfg = client.get("/api/v1/config")
        assert cfg.headers["etag"] == f'"{cfg.json()["id"]}"' and cfg.json()["derived"]["range_bins"] == 256
        applied = client.put("/api/v1/config", json={"cfg": packaged_profiles()["low_latency"].text})
        assert applied.status_code == 202 and applied.json()["origin"] == "raw" and engine.profiles["raw"].n_doppler == 32
        doc = client.get("/api/v1/asyncapi.json").json()
        assert doc["asyncapi"] == "3.0.0"
        assert set(doc["components"]["messages"]) == {"config", "frame", "labels", "status", "activity", "rotor"}
        assert client.get("/api/v1/events?types=nope").status_code == 400
        labels = client.get("/api/v1/labels").json()
        assert labels["type"] == "dev.radarscope.labels.v1" and labels["specversion"] == "1.0" and labels["data"]["scene"] == "empty"
    bus = engine.bus
    assert bus.emitted["frame"] == 20 and bus.emitted["labels"] == 4 and bus.emitted["config"] == 1
    # a client that reconnects with the last sequence it saw gets the labels it missed, in order
    first = int(bus.recent["labels"][0]["sequence"])
    sub = bus.subscribe(parse_types("labels"), after=first)
    got = [int(sub.queue.get_nowait()["sequence"]) for _ in range(sub.queue.qsize())]
    assert got == sorted(got) and len(got) == 3 and min(got) > first
    fresh = bus.subscribe(parse_types(None))  # a new client: the current config first
    assert fresh.queue.get_nowait()["type"] == "dev.radarscope.config.v1" and fresh.queue.empty()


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


def test_a_motion_that_repeats_like_a_machine_is_not_a_person(profile):
    # the same reflector, every cycle the same to the sample: an object, shown and not counted
    pipe, states = _run(profile, scene(profile, 320, 0.25, np.random.default_rng(1), uneven=0.0))
    last = states[-1]
    t = last.targets[0]
    assert t.kind == "still" and t.regular
    assert t.cycle_cv is not None and t.cycle_cv <= 0.03
    assert last.people == 0 and last.scene == "empty"
    # a body that breathes unevenly keeps its place as a person
    _, states = _run(profile, scene(profile, 320, 0.25, np.random.default_rng(1)))
    t = states[-1].targets[0]
    assert not t.regular and states[-1].people == 1
    assert t.move_mm == pytest.approx(2 * 2.0 * profile.wavelength_m / (4 * np.pi) * 1e3, rel=0.5)  # +-2 rad of angle
    # the rule can be turned off
    pipe = Pipeline(profile, Settings(regular_cv=0.0))
    for i, z in enumerate(scene(profile, 320, 0.25, np.random.default_rng(1), uneven=0.0)):
        st = pipe.push(parse_packet(i * 0.2, make_packet(i, None, z), 256))
    assert not st.targets[0].regular and st.people == 1


def test_first_period_rate_does_not_report_a_half_or_a_third():
    from radarscope.pipeline import first_period_rate

    fs = 8.0
    t = np.arange(int(30 * fs)) / fs
    x = np.sin(2 * np.pi * 0.35 * t) + 0.3 * np.sin(2 * np.pi * 0.7 * t)  # 21 per minute, a breath-like shape
    rate, quality = first_period_rate(x, fs, 6, 40)
    assert rate == pytest.approx(21.0, abs=0.5) and quality > 0.8


def test_a_person_behind_a_machine_is_not_its_echo():
    from radarscope.pipeline import mark_echoes

    machine = Target("still", 1.98, -1.8, 0.0, 1.98, None, 20.0, regular=True)
    person = Target("still", 2.65, 14.5, 0.6, 2.6, None, 26.0)
    mark_echoes([t for t in (machine, person) if not t.regular], 35.0)
    assert not person.echo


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
        assert {p["name"] for p in system["profiles"]} == {"presence_8hz", "presence_5hz", "room_scan", "doppler_3hz", "low_latency"}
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
