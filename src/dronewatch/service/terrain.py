"""Висота землі над рівнем моря в точці (схід, північ у метрах від початку координат) з файлу, який зробив dronewatch-dem.

Мозаїка Terrarium лежить у піксельній сітці веб-меркатора; для точки рахуємо піксель і беремо білінійну інтерполяцію.
Поза файлом висота невідома (NaN): лінія видимості в таких місцях вважається закритою, а не вільною (див. occlusion.LineOfSight).
"""
import copy
import math
from collections.abc import Iterable
from pathlib import Path

import numpy as np
from numpy.typing import NDArray

from dronewatch.fusion.models import Sensor
from dronewatch.geo import LocalFrame

TILE = 256
IMPACT_HORIZON_S = 120.0   # далі цього часу траєкторію до землі не продовжуємо
IMPACT_STEP_S = 0.25       # крок пошуку зустрічі з землею; всередині кроку інтерполюємо

Arr = NDArray[np.float64]


class Terrain:
    def __init__(self, elev: NDArray[np.float32], zoom: int, tile0: tuple[int, int], origin: tuple[float, float]) -> None:
        self.elev = elev
        self.zoom = zoom
        self.tile0 = tile0
        self.lat0, self.lon0 = origin
        self._frame = LocalFrame(origin)   # ті самі метри, що в дашборді й occlusion.py: рельєф і будинки лягають в одну сітку
        self.height, self.width = elev.shape

    @classmethod
    def load(cls, path: Path, origin: tuple[float, float]) -> "Terrain":
        """origin: (lat, lon) точки (0, 0) системи датчиків. Пошкоджений файл це виняток, а не тиша."""
        with np.load(path) as z:
            elev, zoom, tile0 = z["elev"], int(z["zoom"][0]), z["tile0"]
        if elev.ndim != 2 or elev.shape[0] % TILE or elev.shape[1] % TILE or not 0 <= zoom <= 22 or len(tile0) != 2:
            raise ValueError(f"{path}: пошкоджений файл рельєфу")
        if not np.isfinite(elev).all() or elev.min() < -500 or elev.max() > 9000:
            raise ValueError(f"{path}: висоти поза правдоподібним діапазоном (-500..9000 м)")
        return cls(elev.astype(np.float32), zoom, (int(tile0[0]), int(tile0[1])), origin)

    def _pixels(self, x: Arr, y: Arr) -> tuple[Arr, Arr]:
        lon, lat = self._frame.to_lonlat(x, y)
        n = 2.0 ** self.zoom * TILE
        px = (lon + 180.0) / 360.0 * n - self.tile0[0] * TILE
        py = (1.0 - np.arcsinh(np.tan(np.radians(lat))) / math.pi) / 2.0 * n - self.tile0[1] * TILE
        return px, py

    def elevation(self, x: Arr, y: Arr) -> Arr:
        """Висота землі (м над рівнем моря) для масиву точок будь-якої форми; NaN там, де файл не покриває."""
        px, py = self._pixels(np.asarray(x, float), np.asarray(y, float))
        fx, fy = px - 0.5, py - 0.5   # піксель i має центр у i + 0.5
        i0, j0 = np.floor(fx).astype(int), np.floor(fy).astype(int)
        inside = (i0 >= 0) & (j0 >= 0) & (i0 + 1 < self.width) & (j0 + 1 < self.height)
        i0, j0 = np.clip(i0, 0, self.width - 2), np.clip(j0, 0, self.height - 2)
        tx, ty = fx - i0, fy - j0
        e = self.elev
        v = (e[j0, i0] * (1 - tx) * (1 - ty) + e[j0, i0 + 1] * tx * (1 - ty)
             + e[j0 + 1, i0] * (1 - tx) * ty + e[j0 + 1, i0 + 1] * tx * ty)
        return np.where(inside, v, np.nan)


class GroundFrame:
    """Спільна система висот трекера: z відлічується від землі в точці (0, 0). Датчики стоять на різній землі, тож без цього
    їхні вимірювання не сходяться по висоті, а «висота» рахується від пласкої площини, а не від землі під ціллю.
    Там, де файл рельєфу землі не знає, відповідь NaN або None: висоту над землею не вгадуємо."""

    def __init__(self, terrain: Terrain) -> None:
        self.terrain = terrain
        self.base = float(terrain.elevation(np.array(0.0), np.array(0.0)))
        if math.isnan(self.base):
            raise ValueError("точка (0, 0) поза файлом рельєфу")

    def height(self, x: float, y: float) -> float:
        """Висота землі в точці відносно землі в (0, 0); NaN поза файлом."""
        return float(self.terrain.elevation(np.array(x), np.array(y))) - self.base

    def lift(self, sensors: Iterable[Sensor]) -> list[Sensor]:
        """Копії датчиків для трекера: висота над своєю землею -> висота в спільній системі. Оригінали не змінюються:
        покриття, редактор і конфіг далі рахують висоту датчика від землі під ним."""
        out = []
        for s in sensors:
            ground = self.height(float(s.pos[0]), float(s.pos[1]))
            if math.isnan(ground):
                raise ValueError(f"датчик {s.name} поза файлом рельєфу")
            lifted = copy.copy(s)
            lifted.pos = s.pos.copy()
            lifted.pos[2] += ground
            out.append(lifted)
        return out

    def impact_time(self, x: Arr) -> float | None:
        """Через скільки секунд ціль зі станом x (позиція й швидкість у спільній системі) зустріне землю, якщо збереже
        швидкість. None: не зустріне за IMPACT_HORIZON_S, уже під землею або шлях раніше виходить за файл рельєфу."""
        tau = np.arange(0.0, IMPACT_HORIZON_S + IMPACT_STEP_S, IMPACT_STEP_S)
        ground = self.terrain.elevation(x[0] + x[3] * tau, x[1] + x[4] * tau) - self.base
        gap = x[2] + x[5] * tau - ground
        stop = np.flatnonzero(np.isnan(gap) | (gap <= 0))
        if len(stop) == 0:
            return None
        i = int(stop[0])
        if i == 0 or math.isnan(gap[i]):
            return None
        return float(tau[i - 1] + IMPACT_STEP_S * gap[i - 1] / (gap[i - 1] - gap[i]))


# --- висоти цілі: у трекері z від землі в (0, 0), назовні віддаємо висоту над землею під ціллю; ground=None це пласка земля
def agl(ground: GroundFrame | None, x: Arr) -> tuple[float, bool]:
    """(висота над землею, чи відома земля під ціллю). Поза файлом рельєфу повертає z трекера й False."""
    z = float(x[2])
    if ground is None:
        return z, True
    under = ground.height(float(x[0]), float(x[1]))
    return (z, False) if math.isnan(under) else (z - under, True)


def time_to_ground(ground: GroundFrame | None, x: Arr) -> float | None:
    """Секунди до землі за поточної швидкості; None, якщо ціль не знижується або це невідомо."""
    if x[5] >= -0.5:
        return None
    if ground is not None:
        return ground.impact_time(x)
    return float(x[2]) / -float(x[5]) if x[2] > 0 else None
