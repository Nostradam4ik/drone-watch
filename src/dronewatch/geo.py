"""Точна локальна проєкція: градуси (довгота, широта) <-> метри (схід, північ) від точки origin на еліпсоїді WGS84.

Раніше скрізь стояло «111 320 м на градус, довгота множиться на cos(широти)». Це сфера, а не еліпсоїд: на широті
Парижа (48,9°) справжні значення 111 207 м на градус широти й 73 338 м на градус довготи, тож масштаб по півночі був завищений
на 0,10 %, по сходу занижений на 0,19 % (73 198 м), а радар міряє справжні метри: до ≈6 м на 3 км.
Тут точка (схід, північ) це східний і північний компонент вектора до точки на поверхні еліпсоїда (висота 0) у локальній
системі ENU в origin. Зворотний перехід бере точку (схід, північ, 0) і повертає її довготу й широту. Туди-назад збігається
до кількох міліметрів на 5 км: кривизна лишає точку (схід, північ, 0) на ≈2 м нижче еліпсоїда, і це зсуває її довготу й
широту на міліметри.

Те саме, число в число, в static/app/geo.js: карта в браузері й сервер мають давати однакові метри (перевіряє tests/test_geo.py)."""
import math

import numpy as np
from numpy.typing import ArrayLike, NDArray

A = 6378137.0                    # велика піввісь WGS84, м
F = 1 / 298.257223563            # стиснення
E2 = F * (2 - F)                 # квадрат ексцентриситету

Arr = NDArray[np.float64]


class LocalFrame:
    """Система (схід, північ) у метрах від origin = (lat0, lon0), градуси."""

    def __init__(self, origin: tuple[float, float]) -> None:
        self.lat0, self.lon0 = origin
        la, lo = math.radians(self.lat0), math.radians(self.lon0)
        self._sl, self._cl, self._so, self._co = math.sin(la), math.cos(la), math.sin(lo), math.cos(lo)
        self._o = self._ecef(la, lo, 0.0)

    @staticmethod
    def _ecef(lat: ArrayLike, lon: ArrayLike, h: ArrayLike) -> tuple[Arr, Arr, Arr]:
        lat, lon, h = np.asarray(lat, float), np.asarray(lon, float), np.asarray(h, float)
        n = A / np.sqrt(1 - E2 * np.sin(lat) ** 2)
        return ((n + h) * np.cos(lat) * np.cos(lon), (n + h) * np.cos(lat) * np.sin(lon), (n * (1 - E2) + h) * np.sin(lat))

    def to_xy(self, lon: ArrayLike, lat: ArrayLike) -> tuple[Arr, Arr]:
        """(схід, північ), м, для точок (довгота, широта) у градусах; працює з числами й масивами."""
        x, y, z = self._ecef(np.radians(np.asarray(lat, float)), np.radians(np.asarray(lon, float)), 0.0)
        dx, dy, dz = x - self._o[0], y - self._o[1], z - self._o[2]
        east = -self._so * dx + self._co * dy
        north = -self._sl * self._co * dx - self._sl * self._so * dy + self._cl * dz
        return east, north

    def to_lonlat(self, x: ArrayLike, y: ArrayLike) -> tuple[Arr, Arr]:
        """(довгота, широта), градуси, для точок (схід, північ) у метрах."""
        e, n = np.asarray(x, float), np.asarray(y, float)
        px = self._o[0] - self._so * e - self._sl * self._co * n
        py = self._o[1] + self._co * e - self._sl * self._so * n
        pz = self._o[2] + self._cl * n
        p = np.hypot(px, py)
        lat = np.arctan2(pz, p * (1 - E2))
        for _ in range(4):   # неявна формула широти збігається за 2-3 кроки для точок біля поверхні
            s = np.sin(lat)
            lat = np.arctan2(pz + E2 * (A / np.sqrt(1 - E2 * s * s)) * s, p)
        return np.degrees(np.arctan2(py, px)), np.degrees(lat)
