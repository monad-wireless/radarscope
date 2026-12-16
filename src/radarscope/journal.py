"""The activity journal on disk: the events of ``activity.py``, numbered, stored, and read back.

One line of JSON per event in ``<directory>/YYYY-MM-DD.jsonl`` (the UTC day of the event), append
only. A person can read it with any tool, a batch job can load it into a database, and a restart
loses nothing: the journal reads the tail of its newest files and continues the numbering.

``seq`` grows by one per event for the life of the directory. ``recent`` holds the newest events
in memory, so the app and the summary never read the disk on a request.

A write error (a full disk) is logged and counted. It never stops the radar loop.
"""

from __future__ import annotations

import json
import logging
import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO

from .activity import KINDS, place_name

log = logging.getLogger("radarscope.journal")


@dataclass
class Journal:
    directory: Path | None = None  # None: memory only
    keep: int = 5000

    def __post_init__(self) -> None:
        self.recent: deque[dict] = deque(maxlen=self.keep)
        self.counts = dict.fromkeys(KINDS, 0)  # since the service started
        self.write_errors = 0
        self._fh: IO[str] | None = None
        self._day = ""
        if self.directory is not None and self.directory.exists():
            for p in sorted(self.directory.glob("*.jsonl"))[-3:]:
                try:
                    for line in p.read_text().splitlines():
                        if line.strip():
                            self.recent.append(json.loads(line))
                except (OSError, ValueError) as e:
                    log.warning("ignored %s: %s", p.name, e)
        self.sequence = max((e.get("seq", 0) for e in self.recent), default=0)

    def append(self, events: list[dict]) -> list[dict]:
        """Number and keep the events. Returns them with ``seq``."""
        out = []
        for ev in events:
            self.sequence += 1
            # Through JSON once, so the event in memory is the event a restart would read from the file: plain
            # numbers and lists. The activity module hands over numpy numbers, and a follower that formats one
            # gets "np.float64(1.2)" (2026-12-16: that stopped the database sink for every event after a restart).
            ev = json.loads(json.dumps({"seq": self.sequence, **ev}, default=lambda o: o.item()))  # .item(): a numpy scalar
            self.counts[ev["kind"]] = self.counts.get(ev["kind"], 0) + 1
            self.recent.append(ev)
            out.append(ev)
            self._write(ev)
        return out

    def _write(self, ev: dict) -> None:
        if self.directory is None:
            return
        day = f"{datetime.fromtimestamp(ev['t'], UTC):%Y-%m-%d}"
        try:
            if day != self._day or self._fh is None:
                self.close()
                self.directory.mkdir(parents=True, exist_ok=True)
                self._fh, self._day = open(self.directory / f"{day}.jsonl", "a"), day  # noqa: SIM115  kept open for the day
            self._fh.write(json.dumps(ev, separators=(",", ":")) + "\n")
            self._fh.flush()
        except OSError as e:
            self.write_errors += 1
            log.warning("could not write the activity journal: %s", e)

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None

    # -- read ----------------------------------------------------------------------

    def events(self, limit: int = 200, since: float | None = None, kinds: set[str] | None = None, lines: bool = True) -> list[dict]:
        """The newest events first. ``lines`` False leaves the floor line out of each path."""
        out = []
        for ev in reversed(self.recent):
            if since is not None and ev["t"] <= since:
                break
            if kinds and ev["kind"] not in kinds:
                continue
            out.append(ev if lines or "line" not in ev else {k: v for k, v in ev.items() if k != "line"})
            if len(out) >= limit:
                break
        return out

    def after(self, seq: int, limit: int = 500) -> list[dict]:
        """The events with a number above ``seq``, oldest first, at most ``limit``.

        From memory when memory reaches back that far, else from the files: a follower that was away
        for a long time (a database that was down) still gets every event.
        """
        if seq >= self.sequence:
            return []
        if self.recent and (self.recent[0]["seq"] <= seq + 1 or self.directory is None):
            return [ev for ev in self.recent if ev["seq"] > seq][:limit]
        out: list[dict] = []
        if self._fh is not None:
            self._fh.flush()
        for p in sorted(self.directory.glob("*.jsonl")) if self.directory is not None and self.directory.exists() else []:
            try:
                for line in p.read_text().splitlines():
                    if not line.strip():
                        continue
                    ev = json.loads(line)
                    if ev.get("seq", 0) > seq:
                        out.append(ev)
                        if len(out) >= limit:
                            return out
            except (OSError, ValueError) as e:
                log.warning("skipped the rest of %s: %s", p.name, e)
        return out

    def summary(self, hours: float = 24.0, open_stays: list[dict] | None = None, now: float | None = None) -> dict:
        """Totals over the last ``hours`` from the events in memory: stay time per place, paths between places."""
        now = time.time() if now is None else now
        since = now - hours * 3600
        stays: dict[str, dict] = {}
        moves: dict[str, int] = {}
        paths, length = 0, 0.0
        for ev in self.recent:
            if ev["t"] < since:
                continue
            if ev["kind"] == "stay_end":
                name = place_name(ev["at"])
                at = ev["at"]
                s = stays.setdefault(name, {"place": name, "room": at["room"], "piece": at["piece"], "stays": 0, "seconds": 0.0})
                s["stays"] += 1
                s["seconds"] = round(s["seconds"] + ev["duration_s"], 1)
            elif ev["kind"] == "path":
                paths += 1
                length += ev["length_m"]
                k = f"{place_name(ev['came_from'])} → {place_name(ev['to'])}"
                moves[k] = moves.get(k, 0) + 1
        return {"hours": hours, "events_in_memory": len(self.recent), "oldest_unix": self.recent[0]["t"] if self.recent else None,
                "paths": paths, "path_length_m": round(length, 1),
                "stays": sorted(stays.values(), key=lambda s: -s["seconds"]),
                "moves": [{"move": k, "count": n} for k, n in sorted(moves.items(), key=lambda kv: -kv[1])[:20]],
                "open_stays": [{"place": place_name(s["at"]), "since": s["since"]} for s in open_stays or []]}
