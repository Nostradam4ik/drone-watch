"""Необов'язкова підказка для оператора. Не бере участі у трекінгу чи тривогах."""
from collections import Counter, defaultdict, deque
from collections.abc import Mapping
from typing import Any

from dronewatch.fusion.models import Floats, Sensor

CLASSES = frozenset({"drone", "bird", "aircraft", "vehicle", "other"})


def target_class(value: object) -> str | None:
    return value if isinstance(value, str) and len(value) <= 8 and value in CLASSES else None


class RadarHints:
    def __init__(self) -> None:
        self.votes: dict[int, dict[str, deque[tuple[float, str]]]] = {}

    def update(self, t: float, alive: set[int], buffered: list[tuple[str, Floats, float]], classes: dict[int, str],
               assignments: dict[int, int], sensors: Mapping[str, Sensor], scan_dt: float) -> None:
        # Припущення без польової калібровки: 2 з 3 голосів, вікно у 3 огляди (мінімум 3 с).
        for tid, sources in list(self.votes.items()):
            if tid not in alive:
                del self.votes[tid]
                continue
            for sid, votes in list(sources.items()):
                while votes and t >= votes[0][0]:
                    votes.popleft()
                if not votes:
                    del sources[sid]
            if not sources:
                del self.votes[tid]

        batch: defaultdict[tuple[int, str], set[str]] = defaultdict(set)
        for index, value in classes.items():
            assigned = assignments.get(index)
            if assigned is not None and assigned in alive:
                batch[assigned, buffered[index][0]].add(value)
        for (tid, sid), values in batch.items():
            if len(values) == 1:  # повтори одного радара дають щонайбільше один голос за скан
                votes = self.votes.setdefault(tid, {}).setdefault(sid, deque(maxlen=3))
                expiry = t + 3 * max(1.0, scan_dt, sensors[sid].period)
                votes.append((expiry, next(iter(values))))

    def snapshot(self, tid: int, t: float, rf: bool) -> dict[str, Any]:
        sources = []
        for sid, votes in sorted(self.votes.get(tid, {}).items()):
            counts = Counter(value for expiry, value in votes if t < expiry)
            for value, count in counts.items():
                if count >= 2:
                    sources.append({"sensor_id": sid, "class": value})
        if not sources:
            return {}
        classes = {source["class"] for source in sources}
        conflict = len(classes) > 1 or (rf and bool(classes & {"bird", "aircraft", "vehicle"}))
        return {"radar_hint": {"class": next(iter(classes)) if len(classes) == 1 else None,
                               "sources": sources, "conflict": conflict}}
