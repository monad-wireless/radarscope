from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from radarscope.journal import Journal
from radarscope.pgsink import SCHEMA_SQL, PgDb, PgSink, statements, trip_literal

POSE = {"x": 1.27, "y": 1.85, "z": 0.78, "yaw_deg": -138.0, "mirror": False}
SOFA = {"room": "Living Room", "piece": "sofa_rect_0", "label": "sofa", "on": False, "xy": [-0.6, 1.2]}
FLOOR = {"room": "Living Room", "piece": None, "label": None, "on": False, "xy": [1.0, 2.0]}
T0 = 1797420000.0


def _events() -> list[dict]:
    """A body comes into view, walks to the sofa, stays there for a minute."""
    return [
        {"t": T0, "kind": "occupied", "people": 1},
        {"t": T0 + 4.0, "kind": "path", "track": 3, "start": T0, "duration_s": 4.0, "length_m": 1.79, "mean_speed_ms": 0.45,
         "rooms": ["Living Room"], "came_from": FLOOR, "to": SOFA, "height_vs_radar_m": [-0.6, 0.7],
         "line": [[1.0, 2.0, 0.0], [0.2, 1.6, 2.0], [0.2, 1.6, 2.0], [-0.6, 1.2, 4.0]], "pose": POSE},
        {"t": T0 + 14.0, "kind": "stay_start", "since": T0 + 4.0, "at": SOFA, "arrived_by": 3},
        {"t": T0 + 64.0, "kind": "stay_end", "since": T0 + 4.0, "duration_s": 60.0, "at": SOFA, "arrived_by": 3,
         "arrived_height_vs_radar_m": [-0.6, 0.7], "repeat_per_min": 15.2, "repeat_share": 0.8, "strength_db": 24.0, "pose": POSE},
    ]


def test_an_event_becomes_its_inserts_in_the_floor_frame():
    ev = [{"seq": i + 1, **e} for i, e in enumerate(_events())]
    assert [len(statements(e, "/radarscope/t", "floor-1")) for e in ev] == [1, 2, 1, 2]
    raw_sql, raw = statements(ev[0], "/radarscope/t", "floor-1")[0]
    assert "radar_event" in raw_sql and raw["seq"] == 1 and raw["kind"] == "occupied" and '"people":1' in raw["body"]
    path_sql, path = statements(ev[1], "/radarscope/t", "floor-1")[1]
    assert "radar_path" in path_sql and path["from_piece"] is None and path["to_piece"] == "sofa_rect_0" and path["height_hi_m"] == 0.7
    # metres of the plan become centimetres, and the instant with a repeated time is left out
    assert path["trip"].startswith("SRID=900010;[POINT(100.0 200.0)@2026-12-16 ") and path["trip"].count("POINT") == 3
    assert "POINT(-60.0 120.0)@" in path["trip"] and path["trip"].endswith("+00]")
    stay_sql, stay = statements(ev[3], "/radarscope/t", "floor-1")[1]
    assert "radar_stay" in stay_sql and (stay["x"], stay["y"]) == (-60.0, 120.0) and stay["period"].startswith("[2026-12-16 ")
    assert trip_literal([[0.0, 0.0, 0.0]], T0) is None  # one instant is not a walk
    assert "CREATE TABLE trajectory.radar_path" in SCHEMA_SQL.read_text()


def test_the_journal_gives_old_events_back_from_its_files(tmp_path: Path):
    j = Journal(tmp_path, keep=2)
    j.append(_events())
    assert [e["seq"] for e in j.recent] == [3, 4]  # memory holds the newest two only
    assert [e["seq"] for e in j.after(0)] == [1, 2, 3, 4] and j.after(0)[1]["line"][0] == [1.0, 2.0, 0.0]
    assert [e["seq"] for e in j.after(2)] == [3, 4] and j.after(4) == [] and [e["seq"] for e in j.after(0, limit=3)] == [1, 2, 3]
    j.close()


def test_numpy_numbers_from_the_radar_loop_do_not_reach_the_geometry(tmp_path: Path):
    """The activity module hands over numpy numbers. On 2026-12-16 one printed as "np.float64(...)" into a walk's
    geometry, the database could not parse it, and the sink stopped at that event."""
    import numpy as np
    import psycopg

    from radarscope.pgsink import refused

    ev = _events()[1]
    ev["line"] = [[np.float64(x), np.float64(y), np.float64(t)] for x, y, t in ev["line"]]
    ev["track"] = np.int64(3)
    j = Journal(tmp_path)
    kept = j.append([ev])[0]
    assert type(kept["line"][0][0]) is float and type(kept["track"]) is int and j.recent[-1] == j.after(0)[0]
    assert "np." not in statements(kept, "/radarscope/t", "f")[1][1]["trip"]
    # and when a numpy number does come in (another caller), the literal is still a number
    assert trip_literal(ev["line"], T0).startswith("SRID=900010;[POINT(100.0 200.0)@")
    j.close()
    # a row the database cannot take is skipped; a lost connection is tried again
    assert refused(psycopg.errors.InternalError_("parse error - invalid geometry"))
    assert refused(psycopg.DataError("x")) and refused(KeyError("at"))
    assert not refused(psycopg.OperationalError("connection lost")) and not refused(psycopg.InterfaceError("closed"))
    assert not refused(asyncio.CancelledError())


class FakeDb:
    """Keeps the rows a real database would hold. ``fail`` connections fail first."""

    def __init__(self) -> None:
        self.rows: dict[int, dict] = {}
        self.fail = 0
        self.connects = 0

    async def connect(self) -> FakeDb:
        self.connects += 1
        if self.fail > 0:
            self.fail -= 1
            raise ConnectionError("no route to the database")
        return self

    async def max_seq(self, source: str) -> int:
        return max(self.rows, default=0)

    async def write(self, events: list[dict], source: str, floor: str | None) -> int:
        for ev in events:
            self.rows.setdefault(ev["seq"], ev)
        return 0

    async def close(self) -> None:
        pass


def test_the_sink_catches_up_retries_and_follows_new_events(tmp_path: Path):
    async def go() -> None:
        j = Journal(tmp_path)
        j.append(_events()[:2])
        db = FakeDb()
        db.fail = 2  # the database is away at first
        sink = PgSink(j, "/radarscope/t", "floor-1", db.connect, batch=1, retry_s=0.01, idle_s=5.0)
        task = asyncio.create_task(sink.run())
        for _ in range(200):
            if len(db.rows) == 2:
                break
            await asyncio.sleep(0.01)
        assert sorted(db.rows) == [1, 2] and db.connects == 3 and sink.errors == 2 and sink.status()["lag_events"] == 0
        j.append(_events()[2:])
        assert sink.status()["lag_events"] == 2
        sink.notify()  # what the radar loop does: no wait
        for _ in range(200):
            if len(db.rows) == 4:
                break
            await asyncio.sleep(0.01)
        st = sink.status()
        assert sorted(db.rows) == [1, 2, 3, 4] and st["connected"] and st["pushed"] == 4 and st["cursor"] == 4 and st["last_error"] is None
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        j.close()

    asyncio.run(go())


def test_the_sink_stops_when_the_journal_was_reset(tmp_path: Path):
    async def go() -> None:
        j = Journal(tmp_path)
        j.append(_events()[:1])
        db = FakeDb()
        db.rows = {7: {}}  # the database knows a later entry than the journal has
        sink = PgSink(j, "/radarscope/t", None, db.connect, retry_s=0.01)
        await asyncio.wait_for(sink.run(), 2)
        assert "journal was reset" in sink.status()["halted"] and sorted(db.rows) == [7]
        j.close()

    asyncio.run(go())


NEEDS_DB = "needs RADARSCOPE_TEST_DATABASE_URL: a disposable PostGIS + MobilityDB"


@pytest.mark.skipif(not os.environ.get("RADARSCOPE_TEST_DATABASE_URL"), reason=NEEDS_DB)
def test_a_real_database_takes_the_journal_and_answers_in_sql(tmp_path: Path):
    """Against a disposable database with PostGIS and MobilityDB. It creates the schema, so never a database you keep."""
    import psycopg

    url = os.environ["RADARSCOPE_TEST_DATABASE_URL"]
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS mobilitydb CASCADE")
        conn.execute("INSERT INTO spatial_ref_sys (srid, auth_name, auth_srid, srtext, proj4text) VALUES "
                     "(900010, 'MONAD', 900010, 'LOCAL_CS[\"MONAD Indoor CM\",UNIT[\"centimetre\",0.01]]', '') ON CONFLICT DO NOTHING")
        conn.execute("DROP TABLE IF EXISTS trajectory.radar_stay, trajectory.radar_path, trajectory.radar_event")
        conn.execute(SCHEMA_SQL.read_text())

    async def go() -> dict:
        j = Journal(tmp_path)
        bad = {"t": T0 + 70.0, "kind": "path", "track": 4, "start": T0 + 65.0, "duration_s": 5.0, "length_m": 1.0, "mean_speed_ms": 0.2,
               "rooms": [], "came_from": FLOOR, "to": SOFA, "height_vs_radar_m": None, "line": [[0.0, 0.0, 0.0], [float("nan"), 1.0, 1.0]],
               "pose": POSE}
        # a walk that ends before it starts: the table's CHECK refuses it, and the sink must go on
        backward = {**_events()[1], "t": T0 + 75.0, "start": T0 + 80.0, "track": 5}
        j.append([*_events(), bad, backward])
        # an event in memory whose walk holds a text where a number must be: no row can be built from it.
        # The sink must keep the raw row and go on to the events after it.
        j.recent.append({**_events()[1], "seq": 7, "t": T0 + 90.0, "start": T0 + 85.0, "track": 6,
                         "line": [["not a number", 2.0, 0.0], [0.0, 1.0, 1.0]]})
        j.sequence = 7
        sink = PgSink(j, "/radarscope/test", "floor-1", lambda: PgDb.connect(url))
        db = await PgDb.connect(url)
        assert await db.max_seq("/radarscope/test") == 0
        first = await sink.push_once(db)
        sink.cursor = 0
        again = await sink.push_once(db)  # the same events once more: nothing doubles
        await db.close()
        j.close()
        return {"first": first, "again": again, "rejected": sink.rejected}

    out = asyncio.run(go())
    # the backward walk and the walk with a text for a number: each refused in both pushes
    assert out["first"] == 7 and out["again"] == 7 and out["rejected"] == 4
    with psycopg.connect(url) as conn:
        counts = conn.execute(
            "SELECT (SELECT count(*) FROM trajectory.radar_event), (SELECT count(*) FROM trajectory.radar_path), "
            "(SELECT count(*) FROM trajectory.radar_stay), (SELECT count(*) FROM trajectory.radar_event WHERE rejected)").fetchone()
        assert counts == (7, 1, 1, 3)  # every entry is kept raw; the three bad walks have no typed row and say so
        # MobilityDB reads the walk: its length in the floor frame (cm), its time, and where it was after 2 s
        length, seconds, mid = conn.execute(
            "SELECT length(trip), extract(epoch FROM duration(trip)), "
            "ST_AsText(valueAtTimestamp(trip, startTimestamp(trip) + interval '2 seconds')) FROM trajectory.radar_path").fetchone()
        assert length == pytest.approx(178.9, abs=0.2) and float(seconds) == pytest.approx(4.0) and mid == "POINT(20 160)"
        # a walk and the stay it ended in: the stay starts when the walk ends, at the walk's last point
        joined = conn.execute(
            "SELECT s.label, extract(epoch FROM duration(s.period)), ST_Distance(s.position, endValue(p.trip)) "
            "FROM trajectory.radar_stay s JOIN trajectory.radar_path p ON p.source = s.source AND p.track = s.arrived_by "
            "AND p.ended <= lower(s.period) + interval '1 second'").fetchone()
        assert joined[0] == "sofa" and float(joined[1]) == pytest.approx(60.0) and joined[2] == pytest.approx(0.0)
