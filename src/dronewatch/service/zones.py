"""Зони тривоги: коло на місцевості з рівнем небезпеки."""
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np

from dronewatch.fusion.models import Floats

Level = Literal["NONE", "WARNING", "CRITICAL"]
LEVELS: dict[Level, int] = {"NONE": 0, "WARNING": 1, "CRITICAL": 2}


@dataclass(eq=False)
class Zone:
    name: str
    radius: float
    level: Level
    center: Any = (0.0, 0.0)   # приймає кортеж чи масив; зберігається як масив

    def __post_init__(self) -> None:
        self.center = np.asarray(self.center, float)

    def contains(self, pos: Floats) -> bool:
        return bool(np.linalg.norm(pos[:2] - self.center) <= self.radius)

    def beyond(self, pos: Floats, margin: float) -> bool:
        """Точка далі за межу більш як на margin. Не заперечення contains: для NaN обидва дають False."""
        return bool(np.linalg.norm(pos[:2] - self.center) > self.radius + margin)

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "radius": self.radius, "level": self.level, "center": self.center.tolist()}


def highest_zone(zones: Iterable[Zone], pos: Floats) -> Zone | None:
    """Зона найвищого рівня, що містить точку (за рівних перемагає перша в списку); None, якщо точка поза зонами."""
    best: Zone | None = None
    for z in zones:
        if z.contains(pos) and (best is None or LEVELS[z.level] > LEVELS[best.level]):
            best = z
    return best
