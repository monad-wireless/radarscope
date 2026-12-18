"""The service's event stream: CloudEvents 1.0 envelopes with a sequence number and a replay buffer.

Every event is a JSON object in the CloudEvents structured mode:

    {"specversion": "1.0", "id": "<epoch>-<sequence>", "sequence": "<sequence>",
     "source": "/radarscope/<host>", "type": "dev.radarscope.<name>.v1",
     "time": "<RFC 3339, the radar host's clock>", "datacontenttype": "application/json",
     "data": {...}}

``sequence`` (the CloudEvents sequence extension) grows by one per event of the service
process, whatever its type. A client that sees a gap knows that it lost events. ``epoch``
changes when the service restarts, so an id is never used twice. The bus keeps the last
``keep`` events of each type except ``frame``, so a client that reconnects with the last
sequence it saw gets what it missed, and a new client gets the current ``config`` at once.

A subscriber is a bounded queue. When a client reads too slowly the oldest event is dropped:
the radar loop never waits for a client, and the newest data is never held behind old data.
"""

from __future__ import annotations

import asyncio
import socket
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime

TYPES = ("config", "frame", "labels", "status", "activity", "rotor")
OPT_IN = frozenset({"frame", "rotor"})  # sent only when asked for: frame is high-rate, rotor came later (v1 subscribers keep their default)
PREFIX = "dev.radarscope."


def _rfc3339(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(eq=False)
class Subscriber:
    types: frozenset[str]
    queue: asyncio.Queue[dict]
    dropped: int = 0


@dataclass
class EventBus:
    keep: int = 300  # replay depth per type (labels at 1 Hz: five minutes)
    queue_size: int = 32

    def __post_init__(self) -> None:
        self.epoch = format(int(time.time()), "x")
        self.source = f"/radarscope/{socket.gethostname()}"
        self.sequence = 0
        self.subscribers: set[Subscriber] = set()
        self.recent: dict[str, deque[dict]] = {t: deque(maxlen=1 if t == "config" else self.keep) for t in TYPES if t != "frame"}
        self.emitted = dict.fromkeys(TYPES, 0)
        self.dropped = 0

    def emit(self, kind: str, data: dict, t: float | None = None) -> dict:
        self.sequence += 1
        ev = {
            "specversion": "1.0", "id": f"{self.epoch}-{self.sequence}", "sequence": str(self.sequence),
            "source": self.source, "type": f"{PREFIX}{kind}.v1",
            "time": _rfc3339(t if t is not None else time.time()),
            "datacontenttype": "application/json", "data": data,
        }
        self.emitted[kind] += 1
        if kind in self.recent:
            self.recent[kind].append(ev)
        for sub in self.subscribers:
            if kind not in sub.types:
                continue
            if sub.queue.full():
                sub.queue.get_nowait()
                sub.dropped += 1
                self.dropped += 1
            sub.queue.put_nowait(ev)
        return ev

    def subscribe(self, types: frozenset[str], after: int | None = None) -> Subscriber:
        """``after``: the last sequence the client saw. Without it the client gets the current config only."""
        sub = Subscriber(types, asyncio.Queue(maxsize=self.queue_size))
        backlog = [ev for kind, q in self.recent.items() if kind in types for ev in q
                   if (int(ev["sequence"]) > after if after is not None else kind == "config")]
        for ev in sorted(backlog, key=lambda e: int(e["sequence"]))[-self.queue_size:]:
            sub.queue.put_nowait(ev)
        self.subscribers.add(sub)
        return sub

    def unsubscribe(self, sub: Subscriber) -> None:
        self.subscribers.discard(sub)

    def latest(self, kind: str) -> dict | None:
        q = self.recent.get(kind)
        return q[-1] if q else None


def parse_types(raw: str | None) -> frozenset[str]:
    """``types=labels,config`` -> the set; absent -> every type except the opt-in ones (``frame``, ``rotor``)."""
    if not raw:
        return frozenset(t for t in TYPES if t not in OPT_IN)
    want = frozenset(x.strip() for x in raw.split(",") if x.strip())
    if bad := want - set(TYPES):
        raise ValueError(f"unknown event types {sorted(bad)}; known: {list(TYPES)}")
    return want


@dataclass
class LatencyStats:
    """Service-side delay per frame: from the last byte of the packet at the host to the emitted event."""

    window: deque = field(default_factory=lambda: deque(maxlen=600))

    def add(self, ms: float) -> None:
        self.window.append(ms)

    def summary(self) -> dict:
        if not self.window:
            return {"p50_ms": None, "p95_ms": None, "max_ms": None}
        w = sorted(self.window)
        return {"p50_ms": round(w[len(w) // 2], 2), "p95_ms": round(w[int(len(w) * 0.95)], 2), "max_ms": round(w[-1], 2)}
