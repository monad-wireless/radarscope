"""The pan rotor: schedule, controller against the firmware's protocol (FakeLink), API, and what the engine does
with a turning radar. These tests check radarscope against the firmware's design; nothing here has run on a rotor."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import numpy as np
import pytest
from conftest import make_packet, scene

from radarscope.archive import Archive
from radarscope.config import load_config
from radarscope.engine import Engine
from radarscope.events import parse_types
from radarscope.recorder import Recorder
from radarscope.rotor import FakeLink, Rotor, RotorError, RotorSettings, Schedule, turned_pose
from radarscope.scene import Pose

T0 = 1_800_000_000.0


class FakeClock:
    """Time moves only when something sleeps: a sleep of s seconds ends at its start + s."""

    def __init__(self, t: float = T0) -> None:
        self.t = t

    def now(self) -> float:
        return self.t

    async def sleep(self, s: float) -> None:
        start = self.t
        await asyncio.sleep(0)
        self.t = max(self.t, start + max(0.0, s))
        await asyncio.sleep(0)


async def until(cond, steps: int = 20000) -> None:  # noqa: ANN001
    for _ in range(steps):
        if cond():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition not reached")


def rig(schedule: Schedule | None = None, state_path: Path | None = None, speed: float = 36.0):  # noqa: ANN201
    clock = FakeClock()
    link = FakeLink(clock, speed_dps=speed)
    rotor = Rotor(link, RotorSettings(enabled=True, port="fake", schedule=schedule or Schedule()), state_path=state_path, clock=clock)
    events: list[dict] = []
    rotor.emit = lambda kind, data: events.append(data)
    return clock, link, rotor, events


# -- schedule and geometry ------------------------------------------------------------------------


def test_schedule_refuses_what_cannot_run_and_orders_tours():
    assert Schedule().problems() == []
    p = Schedule(mode="sectors", sectors=[-60, 200], dwell_s=5, cycle_every_s=10).problems(12.0)
    assert any("165" in x for x in p) and any("dwell_s" in x for x in p) and any("shorter than one tour" in x for x in p)
    s = Schedule(mode="sectors", sectors=[-60, 0, 60], order="pingpong")
    assert s.tour(0) == [-60, 0, 60] and s.tour(1) == [60, 0, -60]
    assert Schedule(sectors=[1, 2], order="cycle").tour(1) == [1, 2]
    assert s.etag() != Schedule(mode="sectors", sectors=[-60, 0, 61]).etag()
    with pytest.raises(ValueError):
        Schedule.from_dict({"mode": "sectors", "speed": 3})


def test_a_positive_turn_moves_the_boresight_counter_clockwise_on_the_plan():
    # radar point (0, 1): straight ahead. At yaw 0 it lies on the plan's +Y. Turned +90 deg (counter-clockwise from
    # above) it must lie on -X.
    pose = turned_pose(Pose(0, 0, 1, 0.0), 90.0)
    s, b = pose.axes()
    x, y = 0.0 * s + 1.0 * b
    assert pose.yaw_deg == -90.0 and x == pytest.approx(-1.0) and y == pytest.approx(0.0, abs=1e-12)
    assert turned_pose(Pose(yaw_deg=170.0), -20.0).yaw_deg == pytest.approx(-170.0)  # wraps into (-180, 180]


# -- controller ------------------------------------------------------------------------------------


def test_rotor_homes_moves_pairs_answers_and_forgets_its_place_on_a_board_reset():
    async def go() -> None:
        clock, link, rotor, events = rig()
        task = asyncio.create_task(rotor.run())
        await until(lambda: rotor.state["connected"])
        with pytest.raises(RotorError) as e:
            rotor.request_goto(30)
        assert e.value.status == 409  # not homed
        rotor.request_home()
        await until(lambda: rotor.state["homed"] and not rotor.pose()["moving"])
        assert rotor.state["deg"] == 0 and rotor.counters["homes"] == 1
        assert not rotor.pose()["settled"]  # settle_s not yet passed
        await clock.sleep(1.0)
        assert rotor.pose()["settled"] and rotor.pose()["home"]
        dwell = rotor.state["dwell_id"]
        rotor.request_goto(60)
        await until(lambda: rotor.state["deg"] == 60 and not rotor.pose()["moving"])
        assert rotor.state["dwell_id"] == dwell + 1 and not rotor.pose()["home"]
        assert all("#r" in line for line in link.sent if line.split()[0] in ("home", "go"))  # every command has an id
        with pytest.raises(RotorError) as e:
            rotor.request_goto(200)
        assert e.value.status == 422
        await link.reboot()
        await until(lambda: not rotor.state["homed"])
        assert rotor.pose()["deg"] is None and any(ev["reason"] == "boot" for ev in events)
        task.cancel()

    asyncio.run(go())


def test_home_from_the_minus_side_steps_to_plus_first():
    async def go() -> None:
        clock, link, rotor, _ = rig()
        task = asyncio.create_task(rotor.run())
        await until(lambda: rotor.state["connected"])
        rotor.request_home()
        await until(lambda: rotor.state["homed"] and not rotor.pose()["moving"])
        rotor.request_goto(-90)
        await until(lambda: rotor.state["deg"] == -90 and not rotor.pose()["moving"])
        link.sent.clear()
        rotor.request_home()
        await until(lambda: rotor.counters["homes"] == 2)
        assert [line.split()[0:2] for line in link.sent if not line.startswith("status")][:2] == [["go", "20.000"], ["home", "#r4"]]
        task.cancel()

    asyncio.run(go())


def test_sectors_tour_pingpong_without_a_second_dwell_at_the_ends():
    async def go() -> None:
        clock, link, rotor, events = rig(Schedule(mode="sectors", sectors=[-30, 0, 30], dwell_s=12, settle_s=1, home_every_cycles=0))
        task = asyncio.create_task(rotor.run())
        await until(lambda: rotor.state["tours"] >= 3, steps=200000)
        gos = [float(line.split()[1]) for line in link.sent if line.startswith("go ")]
        assert gos[:5] == [-30, 0, 30, 0, -30]  # home first (deg 0), then the tour; the end sectors are not visited twice
        dwells = [ev for ev in events if ev["reason"] == "dwell"]
        assert dwells and all(ev["next_move_t"] is not None for ev in dwells)
        task.cancel()

    asyncio.run(go())


def test_periodic_schedule_rests_between_tours():
    async def go() -> None:
        sched = Schedule(mode="sectors", sectors=[-45, 45], order="cycle", dwell_s=12, settle_s=1, cycle_every_s=300, rest_deg=0,
                         home_every_cycles=0)
        clock, link, rotor, events = rig(sched)
        task = asyncio.create_task(rotor.run())
        await until(lambda: rotor.state["phase"] == "rest", steps=200000)
        start = rotor.state["next_move_t"] - 300
        assert rotor.state["deg"] == 0 and [float(x.split()[1]) for x in link.sent if x.startswith("go ")] == [-45, 45, 0]
        await until(lambda: rotor.state["tours"] >= 2, steps=200000)
        second = [e for e in events if e["reason"] == "dwell"][2]  # the first dwell of the second tour
        assert second["next_move_t"] - 13 >= start + 300 - 1e-6  # the second tour began only after cycle_every_s
        task.cancel()

    asyncio.run(go())


def test_manual_move_stops_the_tour_and_the_schedule_is_kept_on_disk(tmp_path: Path):
    async def go() -> None:
        path = tmp_path / "rotor.json"
        clock, link, rotor, _ = rig(Schedule(mode="sectors", sectors=[-30, 30], dwell_s=12), state_path=path)
        task = asyncio.create_task(rotor.run())
        await until(lambda: rotor.state["phase"] == "dwell", steps=200000)
        rotor.request_goto(10)
        assert rotor.schedule.mode == "manual" and json.loads(path.read_text())["schedule"]["mode"] == "manual"
        await until(lambda: rotor.state["deg"] == 10 and not rotor.pose()["moving"], steps=200000)
        assert rotor.reset_schedule()["schedule"]["mode"] == "sectors" and not path.exists()
        task.cancel()

    asyncio.run(go())


def test_a_stored_schedule_wins_over_the_config_and_survives_a_restart(tmp_path: Path):
    path = tmp_path / "rotor.json"
    path.write_text(json.dumps({"schedule": {"mode": "sectors", "sectors": [-20, 20], "dwell_s": 30}}))
    _, _, rotor, _ = rig(Schedule(), state_path=path)
    assert rotor.schedule.sectors == [-20, 20] and rotor.info()["schedule_origin"] == "stored"


def test_config_reads_the_rotor_section(tmp_path: Path):
    cfg = tmp_path / "c.toml"
    cfg.write_text('[rotor]\nenabled = true\nport = "/dev/serial/by-id/x"\nsign = -1\n'
                   'mode = "sectors"\nsectors = [-90, 90]\ndwell_s = 20\n')
    c = load_config(cfg)
    assert c.rotor.enabled and c.rotor.sign == -1 and c.rotor.schedule.sectors == [-90.0, 90.0]
    for bad in ('[rotor]\nspeed = 3\n', '[rotor]\nsign = 2\n', '[rotor]\nenabled = true\n', '[rotor]\ndwell_s = 3\n'):
        cfg.write_text(bad)
        with pytest.raises(ValueError):
            load_config(cfg)
    assert "rotor" not in parse_types(None) and "rotor" in parse_types("rotor,labels")


# -- API -------------------------------------------------------------------------------------------


class _Sensor:
    name = "serial:test"

    def __init__(self, packets: list[tuple[float, bytes]]) -> None:
        self.packets = packets

    async def records(self):  # noqa: ANN201
        for item in self.packets:
            yield item


def test_api_controls_the_rotor_with_token_etag_and_problem_details(profile, tmp_path: Path):
    from fastapi.testclient import TestClient

    from radarscope.profile import packaged_profiles
    from radarscope.server import create_app

    bare = Engine(packaged_profiles(), lambda p: _Sensor([]), Recorder(tmp_path), loop_source=False)
    with TestClient(create_app(bare)) as client:
        assert client.get("/api/v1/rotor").status_code == 404
        assert not client.get("/api/v1/capabilities").json()["rotor"]["enabled"]

    rotor = Rotor(FakeLink(speed_dps=1e6), RotorSettings(enabled=True, port="fake"), state_path=tmp_path / "rotor.json")
    engine = Engine(packaged_profiles(), lambda p: _Sensor([]), Recorder(tmp_path), loop_source=False, rotor=rotor)
    h = {"x-radarscope-token": "t"}
    with TestClient(create_app(engine, token="t")) as client:
        for _ in range(200):
            if client.get("/api/v1/rotor").json()["connected"]:
                break
        r = client.get("/api/v1/rotor")
        assert r.status_code == 200 and r.headers["etag"] == f'"{r.json()["schedule_etag"]}"'
        assert client.post("/api/v1/rotor/home").status_code == 401
        assert client.post("/api/v1/rotor/goto", json={"deg": 10}, headers=h).status_code == 409  # not homed
        assert client.post("/api/v1/rotor/home", headers=h).status_code == 202
        for _ in range(200):
            if client.get("/api/v1/rotor").json()["homed"] and not client.get("/api/v1/rotor").json()["busy"]:
                break
        assert client.post("/api/v1/rotor/goto", json={"deg": 400}, headers=h).status_code == 422  # pydantic range
        assert client.post("/api/v1/rotor/goto", json={"deg": 30}, headers=h).status_code == 202
        bad = client.put("/api/v1/rotor/schedule", json={"mode": "sectors", "dwell_s": 2}, headers=h)
        assert bad.status_code == 422 and bad.headers["content-type"] == "application/problem+json" and bad.json()["problems"]
        stale = client.put("/api/v1/rotor/schedule", json={"mode": "manual"}, headers={**h, "if-match": '"0"'})
        assert stale.status_code == 412
        etag = client.get("/api/v1/rotor").headers["etag"]
        ok = client.put("/api/v1/rotor/schedule", json={"mode": "sectors", "sectors": [-20, 20], "dwell_s": 15},
                        headers={**h, "if-match": etag})
        assert ok.status_code == 200 and ok.json()["schedule"]["sectors"] == [-20.0, 20.0]
        assert client.post("/api/v1/rotor/stop", headers=h).json()["schedule"]["mode"] == "manual"
        assert client.delete("/api/v1/rotor/schedule", headers=h).json()["schedule_origin"] == "config"
        assert "radarscope_rotor_connected 1" in client.get("/metrics").text
        assert client.get("/api/v1/capabilities").json()["rotor"]["enabled"]
        assert "rotor" in client.get("/api/v1/asyncapi.json").json()["components"]["messages"]


# -- the journal across a turn away and back ---------------------------------------------------------


def _state(t: float, people: int = 0, tracks: list | None = None, stills: list | None = None):  # noqa: ANN202
    from types import SimpleNamespace

    targets = [SimpleNamespace(kind="still", echo=False, regular=False, x=x, y=y, dwell_s=0.0, breath_per_min=None,
                               echo_repeat_per_min=None, strength=20.0) for x, y in (stills or [])]
    return SimpleNamespace(t=t, scene="moving" if tracks else "empty", people=people, tracks=tracks or [], targets=targets)


def test_return_to_home_closes_what_the_time_away_ended():
    from radarscope.activity import Activity
    from radarscope.scene import Scene

    act = Activity(Scene(None))
    events: list[dict] = []
    for i in range(101):  # 0 to 20 s at home: one walker (track 1) from y 1 to 3, one still body at (1, 2)
        t = i * 0.2
        events += act.update(_state(t, 2, [{"id": 1, "x": 0.0, "y": 1 + 2 * t / 20}], [(1.0, 2.0)]))
    assert [e["kind"] for e in events] == ["occupied", "stay_start"]
    act.suspend()  # the rotor turns away for 40 s
    back = act.update(_state(60.0, 1, [{"id": 1, "x": 2.0, "y": 4.0}]))  # a new window: track id 1 is another body
    kinds = [e["kind"] for e in back]
    assert kinds == ["path", "stay_end"], kinds
    path, stay = back
    # ends where it was last seen (the line keeps a point every 0.15 m), not at the new body at (2, 4)
    assert path["duration_s"] == 20.0 and path["line"][-1][0] == 0.0 and 2.8 <= path["line"][-1][1] <= 3.0
    assert stay["duration_s"] == pytest.approx(20.0, abs=0.01)  # the time away is not in the stay
    assert act.walks[1].t0 == 60.0  # the new body is a new walk


def test_unwatched_time_does_not_count_toward_vacant():
    from radarscope.activity import Activity
    from radarscope.scene import Scene

    act = Activity(Scene(None))
    act.update(_state(0.0, 1))
    assert act.update(_state(15.0, 0)) == []  # empty from 15 s (observed)
    act.update(_state(20.0, 0))
    act.suspend()  # 100 s away
    seen = []
    for t in range(120, 180):  # back at 120 s, still empty: 5 s observed before, 55 s needed after
        seen += [(t, e) for e in act.update(_state(float(t), 0))]
    assert len(seen) == 1 and seen[0][0] == 175 and seen[0][1]["kind"] == "vacant" and seen[0][1]["t"] == 15.0


def test_a_stored_schedule_that_no_longer_passes_falls_back_to_the_config(tmp_path: Path):
    path = tmp_path / "rotor.json"
    path.write_text(json.dumps({"schedule": {"mode": "sectors", "sectors": [-20, 20], "dwell_s": 3}}))
    _, _, rotor, _ = rig(Schedule(mode="manual"), state_path=path)
    assert rotor.schedule.mode == "manual" and rotor.info()["schedule_origin"] == "config"


# -- engine ----------------------------------------------------------------------------------------


class _ScriptedRotor:
    """Stands in for a Rotor: frame i gets pose(i). The engine needs pose(), set_live(), emit and occupied."""

    def __init__(self) -> None:
        self.i = -1
        self.live = None

    def set_live(self, live: bool) -> None:
        self.live = live

    def pose(self) -> dict:
        self.i += 1
        if self.i < 120:  # 24 s settled at 0 deg (dwell 1)
            return {"deg": 0.0, "turn_deg": 0.0, "moving": False, "settled": True, "home": True, "dwell_id": 1, "homed": True,
                    "phase": "dwell"}
        if self.i < 130:  # turning
            return {"deg": 30.0, "turn_deg": 30.0, "moving": True, "settled": False, "home": False, "dwell_id": 1, "homed": True,
                    "phase": "moving"}
        return {"deg": 60.0, "turn_deg": 60.0, "moving": False, "settled": True, "home": False, "dwell_id": 2, "homed": True,
                "phase": "dwell"}


def test_engine_tags_frames_restarts_the_window_per_dwell_and_feeds_room_and_journal_at_home_only(profile, tmp_path: Path):
    frame = scene(profile, 1, None, np.random.default_rng(1))[0]
    packets = [(T0 + 0.2 * i, make_packet(i, None, frame)) for i in range(200)]
    arc = Archive(tmp_path / "continuous", segment_s=3600, min_free_bytes=0)
    rotor = _ScriptedRotor()
    engine = Engine({"presence_5hz": profile}, lambda p: _Sensor(packets), Recorder(tmp_path), profile_name="presence_5hz",
                    loop_source=False, defer_still=False, archive=arc, rotor=rotor)  # type: ignore[arg-type]
    built: list[int] = []
    original = engine._new_pipeline

    def counting(name: str, mode: str):  # noqa: ANN202
        built.append(rotor.i)
        return original(name, mode)

    engine._new_pipeline = counting  # type: ignore[method-assign]
    updates: list[int] = []
    real_update = engine.activity.update
    engine.activity.update = lambda state: (updates.append(rotor.i), real_update(state))[1]  # type: ignore[method-assign]
    asyncio.run(engine.run())

    assert rotor.live is True
    assert engine.room.frames == 120  # only the frames settled at 0 deg
    assert built == [-1, 130]  # the stream start, then the first settled frame of dwell 2
    assert updates and max(updates) < 120  # the journal stopped when the rotor left 0 deg
    assert engine.rotor_pose["deg"] == 60.0
    side = json.loads(arc.segments()[0].with_suffix(".json").read_text())
    assert [(e["turn_deg"], e["moving"]) for e in side["rotor"]] == [(0.0, False), (30.0, True), (60.0, False)]


def test_the_archive_sidecar_holds_the_angles_while_the_segment_is_open(tmp_path: Path):
    arc = Archive(tmp_path, segment_s=3600, min_free_bytes=0)
    pose = {"deg": 0.0, "turn_deg": 0.0, "moving": False}
    arc.write(T0, b"x", "empty", 0, "p", "c", "text", "test", pose)
    arc.write(T0 + 1, b"x", "empty", 0, "p", "c", "text", "test", {**pose, "deg": 30.0, "turn_deg": 30.0, "moving": True})
    running = json.loads(arc.path.with_suffix(".json").read_text())  # not closed: a crash now keeps this
    assert [e["turn_deg"] for e in running["rotor"]] == [0.0, 30.0]
    arc.close()
