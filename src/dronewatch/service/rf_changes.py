"""Свіжі RF-спостереження окремо від накопичених голосів, які визначають модель треку."""
from dataclasses import dataclass, field
from threading import Event, Lock

from dronewatch.service.catalog import DRONES, UNKNOWN_MODEL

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
    _claim: Lock = field(default_factory=Lock, repr=False)

    def claim(self) -> bool:
        # Одноразово: або запис почався, або скан скасував прострочену роботу.
        return self._claim.acquire(blocking=False)


@dataclass
class RFHistory:
    stable: str | None = None
    candidate: str | None = None
    since: float = 0.0
    count: int = 0
    last_seen: float | None = None
    unclear: float | None = None   # коли востаннє поруч із моделлю звучала невідома або датчик назвав дві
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
        if UNKNOWN_MODEL in models:
            self.unclear = t
        value = CONFLICT if len(known) > 1 else next(iter(known), None)
        if self.pending and t >= self.next_allowed and not self.pending.committed.is_set() and self.pending.claim():
            self.pending.failed.set()
            self.pending = None
        if self.last_seen is not None and t - self.last_seen >= STALE_S:
            self.candidate, self.count = None, 0
        if value is None:
            return None
        self.last_seen = t
        if value != self.candidate:
            self.candidate, self.since, self.count = value, t, 0
        self.count += 1
        if not self._steady():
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

    def _steady(self) -> bool:
        return self.last_seen is not None and self.count >= MIN_SCANS and self.last_seen - self.since >= MIN_SPAN_S

    def current(self, t: float) -> str | None:
        """Про що RF згоден просто зараз: модель, CONFLICT або None, коли стійкої свіжої згоди нема. На відміну від rf_change,
        не залежить від обмеження журналу (INTERVAL_S), тож показує суперечність з першого ж скану."""
        if not self._steady() or self.last_seen is None or t - self.last_seen >= STALE_S:
            return None
        if self.unclear is not None and t - self.unclear < STALE_S:
            return None
        return self.candidate

    def snapshot(self, t: float) -> dict[str, object]:
        change = self.latest()
        details = None
        if change:
            details = {"previous": change.previous, "current": change.current}
            for key, model in list(details.items()):
                if model in DRONES:
                    details[key + "_name"] = DRONES[model]["name"]
        return {
            "rf_stale": self.last_seen is not None and t - self.last_seen >= STALE_S,
            "rf_change": details,
            "rf_current": self.current(t),
        }
