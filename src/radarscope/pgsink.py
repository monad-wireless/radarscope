"""Push the activity journal into PostgreSQL with MobilityDB.

The journal on disk is the record. This sink copies it into a database so that walks and stays can
be queried with SQL beside a floor plan: a walk becomes a ``tgeompoint``, a stay a point with a
time span. The tables are in ``sql/radar_schema.sql``. The owner of the database creates them.

How it keeps the database complete and the radar loop free:

- The sink is a follower of the journal, not a second path beside it. It asks the database for the
  highest ``seq`` it holds for this source, reads the journal after that number, and inserts. The
  first push, a push after an outage and a push of a new event are the same code.
- The radar loop only sets a flag (``notify``). It never waits for the database.
- Every insert is ``ON CONFLICT DO NOTHING`` on ``(source, seq)``, so a repeated push changes nothing.
- A connection error is retried with a growing pause. A row that the database refuses (bad data)
  is kept as a raw journal row marked ``rejected``, and the sink goes on: one bad event must not
  stop the rest.
- When the database holds a higher ``seq`` than the journal, the journal was reset. The sink then
  stops and says so: pushing would silently drop new events. Give the service a new ``source`` name.

``statements`` is a pure function from an event to SQL. ``PgDb`` is the only code that needs the
optional package psycopg (``uv sync --extra postgres``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from .journal import Journal

log = logging.getLogger("radarscope.pgsink")

SCHEMA_SQL = Path(__file__).parent / "sql" / "radar_schema.sql"
SRID = 900010
CM = 100.0  # the plan is in metres, the floor frame of the database in centimetres

Statement = tuple[str, dict]

EVENT_SQL = """
INSERT INTO trajectory.radar_event (source, seq, t, kind, floor, body, rejected)
VALUES (%(source)s, %(seq)s, to_timestamp(%(t)s), %(kind)s, %(floor)s, %(body)s::jsonb, %(rejected)s)
ON CONFLICT (source, seq) DO NOTHING
"""
PATH_SQL = """
INSERT INTO trajectory.radar_path (source, seq, floor, track, started, ended, duration_s, length_m, mean_speed_ms, rooms,
                                   from_room, from_piece, to_room, to_piece, height_lo_m, height_hi_m, pose, trip)
VALUES (%(source)s, %(seq)s, %(floor)s, %(track)s, to_timestamp(%(started)s), to_timestamp(%(ended)s), %(duration_s)s,
        %(length_m)s, %(mean_speed_ms)s, %(rooms)s, %(from_room)s, %(from_piece)s, %(to_room)s, %(to_piece)s,
        %(height_lo_m)s, %(height_hi_m)s, %(pose)s::jsonb, %(trip)s::tgeompoint)
ON CONFLICT (source, seq) DO NOTHING
"""
STAY_SQL = """
INSERT INTO trajectory.radar_stay (source, seq, floor, period, duration_s, room, piece, label, on_piece, position,
                                   arrived_by, repeat_per_min, repeat_share, strength_db, pose)
VALUES (%(source)s, %(seq)s, %(floor)s, %(period)s::tstzspan, %(duration_s)s, %(room)s, %(piece)s, %(label)s, %(on_piece)s,
        ST_SetSRID(ST_MakePoint(%(x)s, %(y)s), 900010), %(arrived_by)s, %(repeat_per_min)s, %(repeat_share)s,
        %(strength_db)s, %(pose)s::jsonb)
ON CONFLICT (source, seq) DO NOTHING
"""


def _stamp(t: float) -> str:
    """A timestamp literal that MobilityDB reads, UTC, to the microsecond."""
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%d %H:%M:%S.%f+00")


def trip_literal(line: list[list[float]], start: float) -> str | None:
    """The walk as a tgeompoint literal. None when fewer than two instants are left.

    An instant whose time does not grow is left out: the journal rounds times to 10 ms, and a
    sequence needs growing times.
    """
    inst, last = [], None
    for x, y, dt in line:
        x, y, dt = float(x), float(y), float(dt)  # a numpy number prints as "np.float64(...)", which is not a coordinate
        if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(dt)):
            continue  # MobilityDB takes a NaN coordinate without an error: it must not get one
        t = round(start + dt, 3)
        if last is not None and t <= last:
            continue
        last = t
        inst.append(f"POINT({x * CM!r} {y * CM!r})@{_stamp(t)}")
    return f"SRID={SRID};[{', '.join(inst)}]" if len(inst) >= 2 else None


def _finite(value):  # noqa: ANN001, ANN202
    """The value with every float that is not a number replaced by None: jsonb refuses NaN and Infinity."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _finite(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_finite(v) for v in value]
    return value


def _number(v: float) -> float:
    v = float(v)
    if not math.isfinite(v):
        raise ValueError("a position that is not a number")
    return v


def refused(exc: BaseException) -> bool:
    """True when the database refused THIS row, so a retry of the same row fails again.

    False for a lost or failed connection: then the whole push is tried again later. Every other database
    error counts as a refusal (bad data, a broken constraint, a literal that does not parse): one event that
    the database never takes must not hold back every event after it.
    """
    try:
        import psycopg
    except ImportError:  # pragma: no cover
        return isinstance(exc, KeyError | TypeError | ValueError)
    if isinstance(exc, psycopg.OperationalError | psycopg.InterfaceError):
        return False
    return isinstance(exc, psycopg.Error | KeyError | TypeError | ValueError)


def event_statement(ev: dict, source: str, floor: str | None, rejected: bool = False) -> Statement:
    """The raw row of an event. It must be valid for any event, because it is also what is kept of a refused one."""
    return EVENT_SQL, {"source": source, "seq": ev["seq"], "t": ev["t"], "kind": ev["kind"], "floor": floor,
                       "body": json.dumps(_finite(ev), separators=(",", ":"), allow_nan=False), "rejected": rejected}


def statements(ev: dict, source: str, floor: str | None) -> list[Statement]:
    """The inserts of one journal event: its raw row, and for a walk or a finished stay its typed row."""
    out = [event_statement(ev, source, floor)]
    key = {"source": source, "seq": ev["seq"], "floor": floor}
    if ev["kind"] == "path":
        trip = trip_literal(ev.get("line") or [], ev["start"])
        if trip is None:
            out[0] = event_statement(ev, source, floor, rejected=True)  # a walk without a usable line: the raw row only
        else:
            h = ev.get("height_vs_radar_m") or [None, None]
            out.append((PATH_SQL, {
                **key, "track": ev["track"], "started": ev["start"], "ended": ev["t"], "duration_s": ev["duration_s"],
                "length_m": ev["length_m"], "mean_speed_ms": ev["mean_speed_ms"], "rooms": list(ev.get("rooms") or []),
                "from_room": ev["came_from"]["room"], "from_piece": ev["came_from"]["piece"],
                "to_room": ev["to"]["room"], "to_piece": ev["to"]["piece"], "height_lo_m": h[0], "height_hi_m": h[1],
                "pose": json.dumps(ev["pose"]), "trip": trip}))
    elif ev["kind"] == "stay_end":
        at = ev["at"]
        out.append((STAY_SQL, {
            **key, "period": f"[{_stamp(ev['since'])}, {_stamp(max(ev['t'], ev['since'] + 0.001))}]", "duration_s": ev["duration_s"],
            "room": at["room"], "piece": at["piece"], "label": at["label"], "on_piece": bool(at["on"]),
            "x": _number(at["xy"][0]) * CM, "y": _number(at["xy"][1]) * CM, "arrived_by": ev.get("arrived_by"),
            "repeat_per_min": ev.get("repeat_per_min"), "repeat_share": ev.get("repeat_share"),
            "strength_db": ev.get("strength_db"), "pose": json.dumps(ev["pose"])}))
    return out


class Db(Protocol):
    """What the sink needs from a database. ``PgDb`` is the real one; a test gives its own."""

    async def max_seq(self, source: str) -> int: ...

    async def write(self, events: list[dict], source: str, floor: str | None) -> int:
        """Insert the events in one transaction. Returns how many typed rows the database refused."""
        ...

    async def close(self) -> None: ...


class PgDb:
    """One psycopg connection. A lost connection raises, and the sink opens a new one."""

    def __init__(self, conn) -> None:  # noqa: ANN001  psycopg.AsyncConnection
        self.conn = conn

    @classmethod
    async def connect(cls, url: str) -> PgDb:
        try:
            import psycopg
        except ImportError as e:  # pragma: no cover
            raise RuntimeError("the database sink needs psycopg: uv sync --extra postgres") from e
        return cls(await psycopg.AsyncConnection.connect(url, autocommit=True, connect_timeout=10, application_name="radarscope"))

    async def max_seq(self, source: str) -> int:
        cur = await self.conn.execute("SELECT coalesce(max(seq), 0) FROM trajectory.radar_event WHERE source = %s", (source,))
        return int((await cur.fetchone())[0])

    async def write(self, events: list[dict], source: str, floor: str | None) -> int:
        rejected = 0
        async with self.conn.transaction():
            for ev in events:
                try:
                    async with self.conn.transaction():  # a savepoint: a refused row takes only its own event back
                        for sql, params in statements(ev, source, floor):
                            await self.conn.execute(sql, params)
                except Exception as e:  # noqa: BLE001  sorted just below: a refusal is kept, anything else goes up
                    if not refused(e):
                        raise
                    rejected += 1
                    log.warning("the database refused journal entry %s (%s): %s", ev.get("seq"), ev.get("kind"), e)
                    await self.conn.execute(*event_statement(ev, source, floor, rejected=True))
        return rejected

    async def close(self) -> None:
        await self.conn.close()


@dataclass
class PgSink:
    journal: Journal
    source: str  # the name of this radar in the database, for example "/radarscope/monad-radar01"
    floor: str | None  # the floor of the database whose frame the plan's coordinates are in
    connect: Callable[[], Awaitable[Db]]
    batch: int = 200
    retry_s: float = 10.0
    retry_max_s: float = 300.0
    idle_s: float = 30.0

    def __post_init__(self) -> None:
        self._wake = asyncio.Event()
        self.connected = False
        self.cursor: int | None = None  # the highest seq the database holds, None before the first answer
        self.pushed = 0
        self.rejected = 0
        self.errors = 0
        self.last_error: str | None = None
        self.last_push_unix: float | None = None
        self.halted: str | None = None

    def notify(self) -> None:
        """The journal has new events. Never blocks: called from the radar loop."""
        self._wake.set()

    def status(self) -> dict:
        lag = None if self.cursor is None else max(0, self.journal.sequence - self.cursor)
        return {"source": self.source, "floor": self.floor, "connected": self.connected, "cursor": self.cursor, "lag_events": lag,
                "pushed": self.pushed, "rejected": self.rejected, "errors": self.errors, "last_error": self.last_error,
                "last_push_unix": self.last_push_unix, "halted": self.halted}

    async def push_once(self, db: Db) -> int:
        """Push everything the journal has after the cursor. Returns the number of events pushed."""
        n = 0
        while True:
            events = await asyncio.to_thread(self.journal.after, self.cursor or 0, self.batch)
            if not events:
                return n
            self.rejected += await db.write(events, self.source, self.floor)
            self.cursor = events[-1]["seq"]
            self.pushed += len(events)
            self.last_push_unix = time.time()
            n += len(events)

    async def run(self) -> None:
        pause = self.retry_s
        while True:
            db: Db | None = None
            try:
                db = await self.connect()
                self.cursor = await db.max_seq(self.source)
                self.connected, self.last_error, pause = True, None, self.retry_s
                if self.cursor > self.journal.sequence:
                    self.halted = (f"the database holds entry {self.cursor} of {self.source}, and the journal is at "
                                   f"{self.journal.sequence}: the journal was reset. Give this service a new database source name.")
                    log.error("%s", self.halted)
                    return
                log.info("database sink connected: %s, the database is at entry %d, the journal at %d",
                         self.source, self.cursor, self.journal.sequence)
                while True:
                    self._wake.clear()  # before the read: an event that comes during the push sets it again
                    await self.push_once(db)
                    try:
                        await asyncio.wait_for(self._wake.wait(), self.idle_s)
                    except TimeoutError:
                        pass
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001  any failure here is "no database now": say it and try again
                self.errors += 1
                self.last_error = f"{type(e).__name__}: {e}"
                log.warning("database sink: %s; next try in %.0f s", self.last_error, pause)
            finally:
                self.connected = False
                if db is not None:
                    try:
                        await db.close()
                    except Exception:  # noqa: BLE001, S110  the connection is gone already
                        pass
            await asyncio.sleep(pause)
            pause = min(pause * 2, self.retry_max_s)
