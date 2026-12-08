"""Теоретична точність позиції цілі в кожній точці: що дає геометрія датчиків, ще до будь-якого трекінгу.

Для цілі в точці p кожен датчик, що її бачить, додає інформацію Фішера J^T R^-1 J (J: якобіан вимірювання за позицією,
R: шум датчика). Сума по датчиках, обернена, дає межу Крамера-Рао для однієї миті (одного скану): кращої похибки позиції
без історії руху не буває. Трекер усереднює в часі й може бути кращим, а на маневрах гіршим; порівняння з ним робить
fusion.accuracy_bench. Систематичні похибки (bias), затримки й помилки координат датчика сюди не входять: це межа
для чесного шуму. Слабка апріорна розмита сфера (PRIOR_*) тримає обернену матрицю скінченною, коли напрямку бракує
(один пеленг не дає відстані): тоді похибка впирається в неї, і це видно як «немає позиції»."""
import math
from collections.abc import Sequence

import numpy as np
from numpy.typing import NDArray

from dronewatch.fusion import detection
from dronewatch.fusion.models import Sensor

PRIOR_H_M = 500.0   # апріорна невизначеність по горизонталі: стеля похибки, коли датчики не дають напрямку
PRIOR_V_M = 100.0   # те саме по висоті
BINS_M = (5, 10, 25, 50, 100)   # межі груп горизонтальної похибки, м; ті самі кольори в редакторі
Floats = NDArray[np.float64]


def _information(s: Sensor, dx: Floats, dy: Floats, dz: Floats) -> Floats:
    """Матриці інформації (n, 3, 3) датчика в точках зі зсувом (dx, dy, dz) від нього до цілі."""
    rho2 = np.maximum(dx * dx + dy * dy, 1.0)
    rho = np.sqrt(rho2)
    daz = np.stack([-dy / rho2, dx / rho2, np.zeros_like(dx)], axis=1)
    if s.kind == "radar":
        r2 = rho2 + dz * dz
        r = np.sqrt(r2)
        dr = np.stack([dx / r, dy / r, dz / r], axis=1)
        de = np.stack([-dz * dx / (rho * r2), -dz * dy / (rho * r2), rho / r2], axis=1)
        rows: list[tuple[Floats, float]] = [(dr, 1 / s.sigma[0] ** 2), (daz, 1 / s.sigma[1] ** 2), (de, 1 / s.sigma[2] ** 2)]
    else:
        rows = [(daz, 1 / s.sigma[0] ** 2)]
    total = np.zeros((len(dx), 3, 3))
    for j, w in rows:
        total += w * (j[:, :, None] * j[:, None, :])
    return total


def position_sigma(sensors: Sequence[Sensor], seen: Sequence[NDArray[np.bool_]], cx: Floats, cy: Floats,
                   alt: float, rel: float = 1.0) -> tuple[Floats, Floats]:
    """(горизонтальна, вертикальна) похибка 1σ у метрах для цілі на висоті alt над точками (cx, cy); NaN там, де не бачить жоден.
    seen[i]: які з точок бачить датчик i (дальність, сектор, лінія видимості). Горизонтальна це sqrt(σx² + σy²).
    rel: відносна помітність дрона (fusion.detection): слабший за еталон сигнал робить вимірювання радара шумнішими."""
    n = len(cx)
    info = np.zeros((n, 3, 3))
    any_seen = np.zeros(n, bool)
    for s, mask in zip(sensors, seen, strict=True):
        if not mask.any():
            continue
        idx = np.flatnonzero(mask)
        dx, dy, dz = cx[idx] - s.pos[0], cy[idx] - s.pos[1], alt - s.pos[2]
        scale = detection.noise_scale(s.pd, s.max_range, s.exponent, np.sqrt(dx * dx + dy * dy + dz * dz), s.size_rel(rel))
        info[idx] += _information(s, dx, dy, dz) / (scale ** 2)[:, None, None]
        any_seen[idx] = True
    info += np.diag([1 / PRIOR_H_M ** 2, 1 / PRIOR_H_M ** 2, 1 / PRIOR_V_M ** 2])
    cov = np.linalg.inv(info)
    h = np.sqrt(np.maximum(cov[:, 0, 0] + cov[:, 1, 1], 0.0))
    v = np.sqrt(np.maximum(cov[:, 2, 2], 0.0))
    h[~any_seen] = v[~any_seen] = math.nan
    return h, v
