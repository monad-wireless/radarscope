"""Pan rotor: the radar on a turning platter, driven by an ESP32-C5 over USB.

The hardware and its firmware live in monad-knowledge ``infra/hardware/radar-mount/`` (``rotor.py`` is the CAD,
``rotor-fw/`` the firmware). The firmware speaks one JSON object per line; a command may end with ``#<id>``
and every reply to it carries that id. This module is the service's side of that link.

    Schedule     what the rotor does by itself: manual, or a tour of sectors with a dwell at each.
                 ``cycle_every_s`` > 0 rests at ``rest_deg`` and starts one tour every so many seconds.
    SerialLink   the USB serial port (pyserial in a thread), DTR and RTS kept low so opening it does not
                 reset the board.
    FakeLink     the firmware's protocol in memory: tests and ``--demo``.
    Rotor        one command in flight at a time, the state the firmware reports, the automatic tour,
                 and ``pose()``: what the engine tags each radar frame with.

Angles: the firmware's degrees, |deg| <= 165, 0 at the hall edge. ``turn_deg = sign * deg`` is the turn of
the radar counter-clockwise seen from above; ``sign`` is set at commissioning. The stored scene pose is the
pose at 0 deg; ``turned_pose`` gives the pose at another angle.

Why frames are tagged and not only logged: a turn changes the whole static scene. The engine starts a new
pipeline window at the start of each dwell (``dwell_id`` changes once the rotor has settled), keeps moving
frames out of the room model and the activity journal, and feeds both only from dwells at 0 deg.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import itertools
import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Protocol

log = logging.getLogger("radarscope.rotor")

LIMIT_DEG = 165.0  # the firmware refuses more; the hard stops are at 170
HOME_TOL_DEG = 0.5  # "at 0 deg" for the room model and the journal
MOVE_LEAD_S = 0.06  # a frame on the UART when the command leaves: count it as moving (about one frame of UART time)
MODES = ("manual", "sectors")
ORDERS = ("pingpong", "cycle")


class RotorError(Exception):
    """A request the rotor cannot do now. ``status`` is the HTTP status the API answers with."""

    def __init__(self, status: int, title: str, detail: str) -> None:
        super().__init__(detail)
        self.status, self.title, self.detail = status, title, detail


class LinkClosed(Exception):
    pass


# -- schedule ------------------------------------------------------------------------------------


@dataclass
class Schedule:
    mode: str = "manual"  # manual: only API commands. sectors: tours of the sectors by itself
    sectors: list[float] = field(default_factory=lambda: [-60.0, 0.0, 60.0])
    order: str = "pingpong"  # pingpong: every other tour backwards. cycle: always in the listed order
    dwell_s: float = 60.0  # still time at each sector after settling
    settle_s: float = 1.0  # after a move, before frames count as still
    cycle_every_s: float = 0.0  # 0: tours back to back. > 0: rest at rest_deg, one tour every this many seconds
    rest_deg: float = 0.0
    home_every_cycles: int = 20  # home again after this many tours; 0: only when the position is unknown
    hold_while_tracking_s: float = 0.0  # > 0: stay on while a body is tracked, up to this much longer

    def problems(self, min_dwell_s: float = 12.0) -> list[str]:
        """Every reason the schedule cannot run. ``min_dwell_s``: the pipeline's warm-up after a new window."""
        p = []
        if self.mode not in MODES:
            p.append(f"mode must be one of {list(MODES)}")
        if self.order not in ORDERS:
            p.append(f"order must be one of {list(ORDERS)}")
        if self.mode == "sectors" and not self.sectors:
            p.append("sectors needs at least one angle")
        if len(self.sectors) > 24:
            p.append("at most 24 sectors")
        if any(abs(a) > LIMIT_DEG for a in [*self.sectors, self.rest_deg]):
            p.append(f"every angle must be within +-{LIMIT_DEG:g} deg")
        if not 0 <= self.settle_s <= 30:
            p.append("settle_s must be 0 to 30")
        if self.dwell_s < min_dwell_s or self.dwell_s > 86400:
            p.append(f"dwell_s must be {min_dwell_s:g} to 86400: each dwell starts a new window, "
                     f"and the first {min_dwell_s:g} s of a window give no still-target decision")
        if self.cycle_every_s < 0:
            p.append("cycle_every_s must be 0 or more")
        elif self.cycle_every_s > 0 and self.cycle_every_s < self.tour_seconds():
            p.append(f"cycle_every_s ({self.cycle_every_s:g}) is shorter than one tour ({self.tour_seconds():.0f} s of dwell)")
        if not 0 <= self.home_every_cycles <= 10000:
            p.append("home_every_cycles must be 0 to 10000")
        if not 0 <= self.hold_while_tracking_s <= 3600:
            p.append("hold_while_tracking_s must be 0 to 3600")
        return p

    def tour(self, index: int) -> list[float]:
        seq = [float(a) for a in self.sectors]
        return seq[::-1] if self.order == "pingpong" and index % 2 == 1 else seq

    def tour_seconds(self) -> float:
        return len(self.sectors) * (self.settle_s + self.dwell_s)

    def etag(self) -> str:
        return hashlib.sha1(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()[:12]

    @classmethod
    def from_dict(cls, d: dict) -> Schedule:
        if extra := set(d) - {f.name for f in fields(cls)}:
            raise ValueError(f"unknown schedule keys: {sorted(extra)}")
        s = cls(**d)
        s.sectors = [float(a) for a in s.sectors]
        return s


def turned_pose(pose, turn_deg: float):  # noqa: ANN001, ANN201  (scene.Pose; kept untyped to avoid the numpy import here)
    """The radar's pose after the rotor turned it ``turn_deg`` counter-clockwise (seen from above).

    The pose's yaw counts from the plan's +Y toward +X, that is clockwise, so the turn lowers it.
    """
    yaw = (pose.yaw_deg - turn_deg + 180.0) % 360.0 - 180.0
    return replace(pose, yaw_deg=yaw)


# -- clock and links -------------------------------------------------------------------------------


class Clock:
    def now(self) -> float:
        return time.time()

    async def sleep(self, s: float) -> None:
        await asyncio.sleep(max(0.0, s))


class Link(Protocol):
    name: str

    async def open(self) -> None: ...
    async def close(self) -> None: ...
    async def send(self, line: str) -> None: ...
    async def read(self) -> dict: ...


_CLOSED = object()


class SerialLink:
    """The firmware's USB-Serial-JTAG port. ``port`` should be a /dev/serial/by-id path."""

    def __init__(self, port: str) -> None:
        self.port = port
        self.name = f"serial:{port}"
        self._ser = None
        self._thread: threading.Thread | None = None
        self._queue: asyncio.Queue | None = None
        self._stop = threading.Event()

    async def open(self) -> None:
        import serial  # pyserial

        def _open():  # noqa: ANN202
            s = serial.Serial()
            s.port, s.baudrate, s.timeout = self.port, 115200, 0.5
            s.dtr = False  # set before open(): toggling them can reset the ESP32
            s.rts = False
            s.open()
            return s

        self._ser = await asyncio.to_thread(_open)
        loop, self._queue = asyncio.get_running_loop(), asyncio.Queue()
        self._stop.clear()

        def reader() -> None:
            assert self._ser is not None and self._queue is not None
            try:
                while not self._stop.is_set():
                    raw = self._ser.readline()
                    text = raw.decode(errors="replace").strip()
                    if not text.startswith("{"):
                        continue  # IDF log lines share the port
                    try:
                        loop.call_soon_threadsafe(self._queue.put_nowait, json.loads(text))
                    except json.JSONDecodeError:
                        log.warning("rotor: unreadable line %r", text[:120])
            except Exception as e:  # noqa: BLE001  (a pulled cable raises from deep inside pyserial)
                log.warning("rotor link closed: %s", e)
            loop.call_soon_threadsafe(self._queue.put_nowait, _CLOSED)

        self._thread = threading.Thread(target=reader, name="rotor-reader", daemon=True)
        self._thread.start()

    async def close(self) -> None:
        self._stop.set()
        if self._ser is not None:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(self._ser.close)
        self._ser = None

    async def send(self, line: str) -> None:
        if self._ser is None:
            raise LinkClosed("not open")
        try:
            await asyncio.to_thread(self._ser.write, (line + "\n").encode())
        except Exception as e:  # noqa: BLE001
            raise LinkClosed(str(e)) from e

    async def read(self) -> dict:
        assert self._queue is not None
        item = await self._queue.get()
        if item is _CLOSED:
            raise LinkClosed("the port closed")
        return item


class FakeLink:
    """The firmware (rotor-fw 0.2) in memory: boot, status, home, go, stop, pos, with timed moves."""

    def __init__(self, clock: Clock | None = None, speed_dps: float = 36.0, start_deg: float = 37.0) -> None:
        self.name = "fake"
        self.clock = clock or Clock()
        self.speed = speed_dps
        self.deg = start_deg  # where the platter really is
        self.homed = False
        self.moving = False
        self.sent: list[str] = []
        self.opened = 0
        self._q: asyncio.Queue = asyncio.Queue()
        self._task: asyncio.Task | None = None
        self._stop = False

    def _pos(self, ev: str, extra: dict | None = None) -> dict:
        return {"ev": ev, **(extra or {}), "t_us": int(self.clock.now() * 1e6), "homed": self.homed, "moving": self.moving,
                "step": round(self.deg * 4096 / 360), "deg": round(self.deg, 3), "hall": abs(self.deg) < 1}

    async def open(self) -> None:
        self.opened += 1
        self.homed, self.moving = False, False
        await self._q.put({"ev": "boot", "fw": "fake"})

    async def close(self) -> None:
        if self._task:
            self._task.cancel()

    async def read(self) -> dict:
        item = await self._q.get()
        if item is _CLOSED:
            raise LinkClosed("closed")
        return item

    def disconnect(self) -> None:
        self._q.put_nowait(_CLOSED)

    async def reboot(self) -> None:
        """A board reset: position unknown."""
        await self._q.put({"ev": "boot", "fw": "fake"})
        self.homed = False

    async def send(self, line: str) -> None:
        self.sent.append(line)
        rid = None
        if " #" in line:
            line, rid = line.rsplit(" #", 1)
        idf = {"id": rid} if rid else {}
        cmd, *args = line.split()
        if cmd in ("home", "go"):
            if self.moving:
                await self._q.put({"ev": "error", **idf, "msg": "busy"})
                return
            if cmd == "go" and not self.homed:
                await self._q.put(self._pos("done", {"cmd": "go", **idf, "ok": False, "err": "not homed"}))
                return
            if cmd == "go" and abs(float(args[0])) > LIMIT_DEG:
                await self._q.put(self._pos("done", {"cmd": "go", **idf, "ok": False, "err": "outside the software limit"}))
                return
            self.moving, self._stop = True, False
            self._task = asyncio.create_task(self._run(cmd, float(args[0]) if args else 0.0, idf))
        elif cmd in ("stop", "pos", "status", "release"):
            if cmd == "stop":
                self._stop = True
            if cmd == "status":
                await self._q.put({"ev": "config", "fw": "fake", "spr": 4096})
            await self._q.put(self._pos("pos", idf))
        else:
            await self._q.put({"ev": "error", **idf, "msg": "unknown command"})

    async def _run(self, cmd: str, target: float, idf: dict) -> None:
        await self._q.put({"ev": "start", "cmd": cmd, **idf, **({"deg": target} if cmd == "go" else {}),
                           "t_us": int(self.clock.now() * 1e6)})
        if cmd == "home":
            target = 0.0
        await self.clock.sleep((abs(target - self.deg) + (30 if cmd == "home" else 0)) / self.speed)
        if self._stop:
            self.moving = False
            await self._q.put(self._pos("done", {"cmd": cmd, **idf, "ok": False, "err": "stopped"}))
            return
        self.deg, self.moving = target, False
        if cmd == "home":
            self.homed = True
        await self._q.put(self._pos("done", {"cmd": cmd, **idf, "ok": True, "err": "ok"}))


# -- controller ------------------------------------------------------------------------------------


@dataclass
class RotorSettings:
    enabled: bool = False
    port: str = ""
    sign: float = 1.0  # +1: a + firmware angle turns the radar counter-clockwise seen from above
    command_timeout_s: float = 120.0
    retry_s: float = 5.0
    schedule: Schedule = field(default_factory=Schedule)


class Rotor:
    def __init__(self, link: Link, settings: RotorSettings, *, state_path: Path | None = None, clock: Clock | None = None,
                 min_dwell_s: float = 12.0) -> None:
        self.link, self.settings, self.clock = link, settings, clock or Clock()
        self.state_path, self.min_dwell_s = state_path, min_dwell_s
        self.emit: Callable[[str, dict], object] = lambda kind, data: None  # the engine connects the event bus
        self.occupied: Callable[[], bool] = lambda: False  # the engine: a body is tracked now
        if p := settings.schedule.problems(min_dwell_s):
            raise ValueError("rotor schedule: " + "; ".join(p))
        self.schedule = settings.schedule
        if state_path is not None and state_path.exists():
            # a stored schedule that no longer passes (a changed min_window_s, a hand edit) must not stop the service
            try:
                stored = Schedule.from_dict(json.loads(state_path.read_text())["schedule"])
                if p := stored.problems(min_dwell_s):
                    raise ValueError("; ".join(p))
                self.schedule = stored
            except (ValueError, KeyError, TypeError) as e:
                log.error("ignored the stored rotor schedule %s, using the config file's: %s", state_path, e)
        self.schedule_origin = "stored" if self.schedule is not settings.schedule else "config"
        # moving: this service considers the frames moving (from the command until "done").
        # fw_moving: what the firmware last said; a cancelled tour leaves the platter turning until its "done".
        self.state: dict = {"connected": False, "homed": False, "moving": False, "fw_moving": False, "deg": None, "target_deg": None,
                            "cmd": None, "error": None, "firmware": None, "phase": "idle", "dwell_id": 0,
                            "arrived_t": None, "move_t": None, "next_move_t": None, "tours": 0, "last_ok_t": None}
        self.counters = {"moves": 0, "homes": 0, "errors": 0, "connects": 0}
        self._lock = asyncio.Lock()
        self._pending: dict[str, tuple[asyncio.Future, frozenset[str]]] = {}
        self._ids = itertools.count(1)
        self._auto: asyncio.Task | None = None
        self._manual: asyncio.Task | None = None
        self._live = asyncio.Event()
        self._live.set()

    # -- what the engine reads, once per frame -----------------------------------------------------

    def pose(self) -> dict:
        st, now = self.state, self.clock.now()
        deg = st["deg"]
        moving = bool(st["moving"] or st["fw_moving"])
        settled = (not moving and st["homed"] and deg is not None and st["arrived_t"] is not None
                   and now - st["arrived_t"] >= self.schedule.settle_s)
        turn = round(self.settings.sign * deg, 3) if deg is not None else None
        return {"deg": deg, "turn_deg": turn, "moving": moving, "settled": settled,
                "home": settled and abs(deg) <= HOME_TOL_DEG, "dwell_id": st["dwell_id"], "homed": st["homed"],
                "phase": st["phase"]}

    def set_live(self, live: bool) -> None:
        """The automatic tour runs only while the engine reads the live sensor."""
        if live:
            self._live.set()
        else:
            self._live.clear()

    def info(self) -> dict:
        st = self.state
        return {"enabled": True, "link": self.link.name, "sign": self.settings.sign, "limit_deg": LIMIT_DEG,
                **{k: st[k] for k in ("connected", "homed", "moving", "deg", "target_deg", "cmd", "error", "firmware",
                                      "phase", "dwell_id", "tours", "next_move_t")},
                "busy": self._lock.locked(), "pose": self.pose(), "counters": dict(self.counters),
                "schedule": asdict(self.schedule), "schedule_etag": self.schedule.etag(), "schedule_origin": self.schedule_origin}

    # -- link ---------------------------------------------------------------------------------------

    def _changed(self, reason: str) -> None:
        st = self.state
        self.emit("rotor", {"reason": reason, **self.pose(), "target_deg": st["target_deg"], "cmd": st["cmd"],
                            "mode": self.schedule.mode, "tours": st["tours"], "next_move_t": st["next_move_t"],
                            "connected": st["connected"], "error": st["error"]})

    async def run(self) -> None:
        """Keep the link open, read it, and run the schedule. Cancel to stop."""
        while True:
            try:
                await self.link.open()
            except Exception as e:  # noqa: BLE001
                self.state.update(connected=False, error=f"cannot open {self.link.name}: {e}")
                await self.clock.sleep(self.settings.retry_s)
                continue
            self.counters["connects"] += 1
            self.state.update(connected=True, error=None)
            self._changed("connected")
            reader = asyncio.create_task(self._read_loop())
            try:
                await self.link.send("status")
                self._restart_auto()
                await reader
            except LinkClosed as e:
                self.state["error"] = f"link closed: {e}"
            finally:
                reader.cancel()
                for t in (self._auto, self._manual):
                    if t is not None:
                        t.cancel()
                self._fail_pending(RotorError(503, "Rotor disconnected", "the rotor's link closed"))
                self.state.update(connected=False, homed=False, moving=False, phase="idle")
                self._changed("disconnected")
                with contextlib.suppress(Exception):
                    await self.link.close()
            await self.clock.sleep(self.settings.retry_s)

    async def _read_loop(self) -> None:
        while True:
            self._on_event(await self.link.read())

    def _fail_pending(self, err: Exception) -> None:
        for fut, _ in self._pending.values():
            if not fut.done():
                fut.set_exception(err)
        self._pending.clear()

    def _on_event(self, ev: dict) -> None:
        st, kind, now = self.state, ev.get("ev"), self.clock.now()
        if kind == "boot":
            # the board reset: the position is unknown until the next home
            st.update(homed=False, fw_moving=False, deg=None, firmware={"fw": ev.get("fw")})
            self._fail_pending(RotorError(503, "Rotor restarted", "the rotor controller restarted during the request"))
            self._changed("boot")
            return
        if kind == "config":
            st["firmware"] = {k: v for k, v in ev.items() if k != "ev"}
            return
        if kind == "start":
            st.update(fw_moving=True, cmd=ev.get("cmd"), target_deg=ev.get("deg", 0.0 if ev.get("cmd") == "home" else None))
            self._changed("start")
        elif kind in ("done", "pos"):
            st.update(homed=bool(ev.get("homed")), fw_moving=bool(ev.get("moving")),
                      deg=ev.get("deg") if ev.get("homed") else None)
            if kind == "done":
                if ev.get("ok"):
                    st.update(arrived_t=now, error=None, last_ok_t=now, dwell_id=st["dwell_id"] + 1)
                    self.counters["homes" if ev.get("cmd") == "home" else "moves"] += 1
                else:
                    st["error"] = f"{ev.get('cmd')}: {ev.get('err')}"
                    self.counters["errors"] += 1
                    st["dwell_id"] += 1  # it stopped somewhere: a new window there too
                    st["arrived_t"] = now
                self._changed("done")
        elif kind == "error":
            st["error"] = ev.get("msg")
            self.counters["errors"] += 1
        rid = ev.get("id")
        if rid in self._pending:
            fut, expect = self._pending[rid]
            if kind == "error" and not fut.done():
                fut.set_exception(RotorError(409, "Rotor refused", str(ev.get("msg"))))
            elif kind in expect and not fut.done():
                fut.set_result(ev)

    async def _command(self, line: str, expect: frozenset[str], timeout: float | None = None) -> dict:
        if not self.state["connected"]:
            raise RotorError(503, "No rotor", f"the rotor is not connected ({self.state['error'] or 'starting'})")
        rid = f"r{next(self._ids)}"
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[rid] = (fut, expect)
        try:
            await self.link.send(f"{line} #{rid}")
            return await asyncio.wait_for(fut, timeout or self.settings.command_timeout_s)
        except TimeoutError as e:
            raise RotorError(504, "Rotor timeout", f"no answer to {line!r}") from e
        except LinkClosed as e:
            raise RotorError(503, "No rotor", str(e)) from e
        finally:
            self._pending.pop(rid, None)

    async def _wait_fw_still(self) -> None:
        """A cancelled tour can leave the platter turning: the firmware would answer the next command with busy."""
        end = self.clock.now() + self.settings.command_timeout_s
        while self.state["fw_moving"]:
            if self.clock.now() > end:
                raise RotorError(504, "Rotor timeout", "the platter did not stop")
            await self.clock.sleep(0.05)

    async def _motion(self, line: str, deg: float, cmd: str, phase: str) -> dict:
        await self._wait_fw_still()
        # frames from now on are moving frames, even before the firmware's "start" arrives
        self.state.update(moving=True, move_t=self.clock.now() - MOVE_LEAD_S, target_deg=deg, cmd=cmd, phase=phase)
        try:
            return await self._command(line, frozenset({"done"}))
        finally:
            self.state["moving"] = False  # fw_moving covers a move the firmware still runs

    async def _move(self, deg: float) -> None:
        ev = await self._motion(f"go {deg:.3f}", deg, "go", "moving")
        if not ev.get("ok"):
            raise RotorError(409, "Move failed", str(ev.get("err")))

    async def _home(self) -> None:
        st = self.state
        # from the - side the firmware's seek runs into the - stop first: go to the + side when the place is known
        if st["homed"] and st["deg"] is not None and st["deg"] <= 0:
            await self._move(20.0)
        ev = await self._motion("home", 0.0, "home", "homing")
        if not ev.get("ok"):
            raise RotorError(409, "Homing failed", str(ev.get("err")))

    # -- the automatic tour ---------------------------------------------------------------------------

    def _restart_auto(self) -> None:
        if self._auto is not None:
            self._auto.cancel()
        self._auto = asyncio.create_task(self._auto_loop()) if self.schedule.mode == "sectors" else None
        if self._auto is None:
            self.state.update(phase="idle", next_move_t=None)

    async def _sleep_until(self, t: float) -> None:
        await self.clock.sleep(t - self.clock.now())

    async def _auto_loop(self) -> None:
        s = self.schedule
        while True:
            try:
                await self._tours(s)
            except RotorError as e:
                self.state.update(error=f"{e.title}: {e.detail}", phase="error")
                self._changed("error")
                await self.clock.sleep(30.0)  # a jammed or unplugged platter: try again, slowly

    async def _wait_live(self) -> None:
        if not self._live.is_set():
            self.state.update(phase="paused", next_move_t=None)
            self._changed("paused")
            await self._live.wait()

    async def _tours(self, s: Schedule) -> None:
        last: float | None = None
        while True:
            await self._wait_live()
            async with self._lock:
                if not self.state["homed"]:
                    await self._home()
            start = self.clock.now()
            for target in s.tour(self.state["tours"]):
                if last is not None and abs(target - last) < 0.05:
                    continue  # a pingpong turn: the end sector was just dwelt at
                await self._wait_live()
                async with self._lock:
                    if self.state["deg"] is None or abs(self.state["deg"] - target) > 0.05:
                        await self._move(target)
                await self._dwell(s)
                last = target
            self.state["tours"] += 1
            if s.home_every_cycles and self.state["tours"] % s.home_every_cycles == 0:
                async with self._lock:
                    await self._home()
                last = None
            if s.cycle_every_s > 0:
                async with self._lock:
                    if self.state["deg"] is None or abs(self.state["deg"] - s.rest_deg) > 0.05:
                        await self._move(s.rest_deg)
                self.state.update(phase="rest", next_move_t=start + s.cycle_every_s)
                self._changed("rest")
                await self._sleep_until(start + s.cycle_every_s)
                last = None

    async def _dwell(self, s: Schedule) -> None:
        end = self.clock.now() + s.settle_s + s.dwell_s
        self.state.update(phase="dwell", next_move_t=end)
        self._changed("dwell")
        await self._sleep_until(end)
        if s.hold_while_tracking_s > 0:
            limit = end + s.hold_while_tracking_s
            while self.clock.now() < limit and self.occupied():
                self.state.update(phase="hold", next_move_t=min(limit, self.clock.now() + 1.0))
                await self.clock.sleep(1.0)

    # -- requests from the API --------------------------------------------------------------------------

    def _to_manual(self) -> None:
        if self.schedule.mode != "manual":
            self._store(replace(self.schedule, mode="manual"))
        if self._auto is not None:
            self._auto.cancel()
            self._auto = None
        self.state.update(phase="idle", next_move_t=None)

    async def _run_manual(self, coro_fn: Callable) -> None:
        try:
            async with self._lock:
                await coro_fn()
        except RotorError as e:
            self.state["error"] = f"{e.title}: {e.detail}"
            self._changed("error")
        finally:
            if self.state["phase"] in ("moving", "homing"):
                self.state["phase"] = "idle"

    def request_goto(self, deg: float) -> dict:
        """Start a move. The schedule switches to manual, so the tour does not take the rotor back."""
        if abs(deg) > LIMIT_DEG:
            raise RotorError(422, "Outside the limit", f"|deg| must be at most {LIMIT_DEG:g}")
        self._check_ready_after_tour()
        if not self.state["homed"]:
            raise RotorError(409, "Not homed", "home the rotor first (POST /api/v1/rotor/home)")
        self._to_manual()  # the tour stops; its task releases the lock as it unwinds
        self._manual = asyncio.create_task(self._run_manual(lambda: self._move(deg)))
        return self.info()

    def request_home(self) -> dict:
        """Home now. A running tour stops and starts again from home once homing ends."""
        resume = self.schedule.mode == "sectors"
        if self._auto is not None:
            self._auto.cancel()
            self._auto = None
        self._check_ready_after_tour()

        async def go() -> None:
            await self._home()

        async def then() -> None:
            await self._run_manual(go)
            if resume and self.schedule.mode == "sectors":
                self._restart_auto()

        self._manual = asyncio.create_task(then())
        return self.info()

    def _check_ready_after_tour(self) -> None:
        # a cancelled tour releases the lock only after its task unwinds; that is not "busy" for the client
        if not self.state["connected"]:
            raise RotorError(503, "No rotor", f"the rotor is not connected ({self.state['error'] or 'starting'})")
        if self._manual is not None and not self._manual.done():
            raise RotorError(409, "Rotor busy", "a move or a homing runs; wait for its done event or stop it")

    async def request_stop(self) -> dict:
        """Stop the move now and switch the schedule to manual."""
        self._to_manual()
        if self.state["connected"]:
            with contextlib.suppress(RotorError):
                await self._command("stop", frozenset({"pos"}), timeout=5.0)
        return self.info()

    def _store(self, s: Schedule) -> None:
        self.schedule = s
        self.schedule_origin = "stored"
        if self.state_path is not None:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(json.dumps({"schedule": asdict(s)}, indent=2) + "\n")

    def set_schedule(self, s: Schedule) -> dict:
        if p := s.problems(self.min_dwell_s):
            raise RotorError(422, "Schedule refused", "; ".join(p))
        self._store(s)
        if self.state["connected"]:
            self._restart_auto()
        self._changed("schedule")
        return self.info()

    def reset_schedule(self) -> dict:
        """Back to the schedule of the config file."""
        if self.state_path is not None:
            self.state_path.unlink(missing_ok=True)
        self.schedule, self.schedule_origin = self.settings.schedule, "config"
        if self.state["connected"]:
            self._restart_auto()
        self._changed("schedule")
        return self.info()
