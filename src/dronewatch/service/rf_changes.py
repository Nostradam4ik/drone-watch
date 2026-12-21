"""Свіжі RF-спостереження окремо від накопичених голосів, які визначають модель треку."""
from dataclasses import dataclass, field
from threading import Event

from dronewatch.service.catalog import UNKNOWN_MODEL

MIN_SCANS = 3
MIN_SPAN_S = 1.0
INTERVAL_S = 30.0
STALE_S = 3.0
CONFLICT = "conflict"


@dataclass(frozen=True)
class RFChange:
    track_id: int
    previous: str
    current: str
    committed: Event = field(default_factory=Event)
    failed: Event = field(default_factory=Event)


@dataclass
class RFHistory:
    stable: str | None = None
    candidate: str | None = None
    since: float = 0.0
    count: int = 0
    last_seen: float | None = None
    next_allowed: float = 0.0
    pending: RFChange | None = None
    published: RFChange | None = None

    def latest(self) -> RFChange | None:
        if self.pending and self.pending.committed.is_set():
            return self.pending
        return self.published

    def observe(self, tid: int, t: float, models: set[str]) -> RFChange | None:
        # Один голос на скан. Суперечність вимагає одночасних голосів різних датчиків.
        known = models - {UNKNOWN_MODEL}
        value = CONFLICT if len(known) > 1 else next(iter(known), None)
        if value is not None:
            self.last_seen = t
        if value != self.candidate or value is None:
            self.candidate, self.since, self.count = value, t, 0
        self.count += 1
        if value is None or self.count < MIN_SCANS or t - self.since < MIN_SPAN_S:
            return None
        if self.pending:
            if self.pending.committed.is_set():
                self.stable = self.pending.current
                self.published = self.pending
            elif not self.pending.failed.is_set():
                return None
            self.pending = None
        if self.stable is None and value != CONFLICT:
            self.stable = value
            return None
        if value == self.stable or t < self.next_allowed:
            return None
        change = RFChange(tid, self.stable or "unknown", value)
        self.pending = change
        self.next_allowed = t + INTERVAL_S
        return change

    def snapshot(self, t: float) -> dict[str, object]:
        change = self.latest()
        return {
            "rf_stale": self.last_seen is not None and t - self.last_seen >= STALE_S,
            "rf_change": {"previous": change.previous, "current": change.current} if change else None,
        }
