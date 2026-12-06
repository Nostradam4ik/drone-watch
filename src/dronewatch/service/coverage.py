"""Покриття буферної зони датчиками: що саме система зможе зробити з ціллю в кожній точці зони (для редактора розстановки)."""
import math
from typing import Any

import numpy as np

from dronewatch.fusion import detection
from dronewatch.fusion.models import Sensor
from dronewatch.service import accuracy as acc
from dronewatch.service.engine import Zone
from dronewatch.service.layout import derive_zones
from dronewatch.service.occlusion import LineOfSight

BLIND, WEAK, GOOD, STRONG = 0, 1, 2, 3
CLASS_NAMES = ("blind", "weak", "good", "strong")
MIN_CROSS = math.radians(20)   # під яким кутом мають перетинатися пеленги, щоб тріангуляція вважалась надійною (трекер відкидає < ~9°)
MAX_CELLS = 6000               # стеля клітинок у відповіді: розмір клітинки росте, поки зони не вміщуються
MAX_GRID = 1_500_000           # стеля сітки навколо всіх зон (охоплювальний прямокутник)
TARGET_ALT_M = 30.0            # на якій висоті над землею рахуємо видимість цілі: типова висота польоту дрона
FLOOR_BINS_M = (10, 30, 60, 120)   # межі груп для карти «з якої висоти видно»; ті самі кольори в editor.js
FLOOR_CEIL_M = 500             # поріг, вищий за це, показуємо як «не видно»: дрон так високо тут уже не питання


def _grid_size(zones: list[Any]) -> float:
    smallest = min(z.radius for z in zones)
    size = min(60.0, max(15.0, round(smallest / 15 / 5) * 5))
    xs0 = min(z.center[0] - z.radius for z in zones)
    xs1 = max(z.center[0] + z.radius for z in zones)
    ys0 = min(z.center[1] - z.radius for z in zones)
    ys1 = max(z.center[1] + z.radius for z in zones)
    area = sum(math.pi * z.radius ** 2 for z in zones)
    while area / size ** 2 > MAX_CELLS or ((xs1 - xs0) / size) * ((ys1 - ys0) / size) > MAX_GRID:
        size *= 1.25
    return size


def _los_info(los: LineOfSight | None) -> dict[str, Any]:
    trees = None if los is None else los.trees
    return {"los": los is not None, "buildings": los is not None and los.buildings is not None,
            "terrain": los is not None and los.terrain is not None, "trees": trees is not None,
            "tree_height_m": None if trees is None else trees.assumed_height}


def _floor_info(lowest: Any) -> dict[str, Any]:
    """Пороги по клітинках і частки груп: до 10, 30, 60, 120 м, вище, не видно."""
    meters = [math.ceil(v - 1e-6) if v <= FLOOR_CEIL_M else None for v in lowest]
    bins = [len(FLOOR_BINS_M) + 1 if m is None else sum(m > edge for edge in FLOOR_BINS_M) for m in meters]
    share = [round(bins.count(k) / len(bins) * 100, 1) if bins else 0.0 for k in range(len(FLOOR_BINS_M) + 2)]
    return {"floor": meters, "floor_stats": share}


def _beam_band(s: Sensor, rho: Any, terrain: Any, cell_ground: Any) -> tuple[Any, Any]:
    """Межі висоти цілі над землею (нижня, верхня), м, у яких вона в вертикальному промені датчика, для клітинок на горизонтальній
    відстані rho. Датчик на висоті s.pos[2] над своєю землею; з рельєфом земля під клітинкою своя (NaN поза файлом: тоді
    межі NaN і клітинка невидима, як і в лінії видимості)."""
    lo, hi = s.elevation_limits()
    eye = float(s.pos[2])
    if terrain is not None:
        eye += float(terrain.elevation(np.array([s.pos[0]]), np.array([s.pos[1]]))[0])
        base = eye - cell_ground
    else:
        base = np.full(len(rho), eye)
    low = base + rho * math.tan(lo) if lo > -np.pi / 2 + 1e-9 else np.full(len(rho), -np.inf)
    high = base + rho * math.tan(hi) if hi < np.pi / 2 - 1e-9 else np.full(len(rho), np.inf)
    return low, high


def _accuracy_info(h: Any, v: Any) -> dict[str, Any]:
    """Похибки по клітинках (None: не бачить жоден), частки груп (BINS_M і «100 м і більше»; останнє «немає позиції») і медіана."""
    fin = np.isfinite(h)
    groups = [len(acc.BINS_M) + 1 if not f else int(sum(x > e for e in acc.BINS_M)) for x, f in zip(h, fin, strict=True)]
    share = [round(groups.count(k) / len(groups) * 100, 1) if groups else 0.0 for k in range(len(acc.BINS_M) + 2)]
    rnd = lambda arr: [round(float(x), 1) if np.isfinite(x) else None for x in arr]   # noqa: E731
    return {"h": rnd(h), "v": rnd(v), "bins_m": list(acc.BINS_M), "stats": share,
            "median_h_m": round(float(np.median(h[fin])), 1) if fin.any() else None}


def coverage(sensors: list[Sensor], zones: list[Zone] | None = None, los: LineOfSight | None = None,
             target_alt: float = TARGET_ALT_M, floor: bool = False, accuracy: bool = False,
             target: str = detection.REF_SIZE) -> dict[str, Any]:
    """Клас кожної клітинки буферних зон (зони виводяться з радарів, див. layout.derive_zones):
    strong: радар І (тріангуляція пеленгами або другий радар) І RF, тобто позиція з висотою, запасний канал і ідентифікація;
    good: є радар (позиція й висота); weak: покриває лише пеленговий датчик чи пара без надійного перетину (грубо, без висоти);
    blind: не бачить жоден.
    zones: зони рушія (бойовий режим бере їх із конфігу); без них зони виводяться з радарів, як у редакторі розстановки.
    los: рельєф і/або будинки; тоді радар і RF бачать ціль на висоті target_alt над землею лише якщо промінь не заходить під землю
    й не впирається в будинок (акустика не затуляється: звук огинає будинки). Без них лінія видимості не рахується, і відповідь
    каже про це: los false, а buildings/terrain показують, що саме враховано.
    floor: ще й для кожної клітинки найменша висота цілі над землею (м, вгору до цілого), з якої її бачить хоч один радар чи RF
    (None: ні з якої до FLOOR_CEIL_M). Акустика не рахується: вона не затуляється й сховала б усі дірки.
    Вертикальний промінь датчика (vfov, tilt) враховано: ціль нижче чи вище променя він не бачить. Біля радара з вузьким
    променем над ним «конус» без огляду; карта висот показує нижню межу, а вище верхнього краю променя ціль теж невидима.
    target: клас розміру дрона (fusion.detection.SIZES: nano, micro, mini, small). Радар бачить клітинку, якщо ймовірність
    виявлення за скан там не менша за PD_SEEN; для малого дрона це ближче за max_range (max_range даташита для мікро).
    accuracy: ще й теоретична похибка позиції цілі на висоті target_alt у кожній клітинці (accuracy.position_sigma): h, v в метрах
    (None: не бачить жоден), частки груп за BINS_M і медіана. Це межа для одного скану без систематичних похибок."""
    if target not in detection.SIZES:
        raise ValueError(f"невідомий клас дрона {target!r}: {', '.join(detection.SIZES)}")
    rel = detection.SIZES[target]
    zones = [z for z in (derive_zones(sensors) if zones is None else zones) if z.level == "WARNING"]
    if not zones:
        empty = dict.fromkeys(CLASS_NAMES, 0.0) | {"total": 0, "ident": 0.0}
        none: dict[str, Any] = {"floor": [], "floor_stats": [0.0] * (len(FLOOR_BINS_M) + 2)} if floor else {}
        if accuracy:
            none["accuracy"] = _accuracy_info(np.array([]), np.array([]))
        return {"cell": 0.0, "cells": [], **_los_info(los), "target_alt_m": target_alt, "target": target, "stats": empty, **none}
    size = _grid_size(zones)
    x0 = math.floor(min(z.center[0] - z.radius for z in zones) / size)
    x1 = math.ceil(max(z.center[0] + z.radius for z in zones) / size)
    y0 = math.floor(min(z.center[1] - z.radius for z in zones) / size)
    y1 = math.ceil(max(z.center[1] + z.radius for z in zones) / size)
    ix, iy = np.meshgrid(np.arange(x0, x1), np.arange(y0, y1), indexing="ij")
    cx, cy = (ix + 0.5) * size, (iy + 0.5) * size
    inside = np.zeros(cx.shape, bool)
    for z in zones:
        inside |= np.hypot(cx - z.center[0], cy - z.center[1]) <= z.radius
    ix, iy, cx, cy = ix[inside], iy[inside], cx[inside], cy[inside]
    n = len(cx)

    radars = np.zeros(n, int)
    rf = np.zeros(n, bool)
    lowest = np.full(n, np.inf)
    seen_by: list[Any] = []   # що бачить кожен датчик (для карти точності)
    bearings: list[tuple[Any, Any]] = []   # (покриває?, напрямок на датчик) для кожного пеленгового датчика
    terrain = None if los is None else los.terrain
    cell_ground: Any = None   # висота землі під клітинками (лише з рельєфом), рахується раз, коли знадобиться
    for s in sensors:
        dx, dy = s.pos[0] - cx, s.pos[1] - cy
        # уся дальність, а не tracker.RADAR_COVER (90%): тут питання «чи дасть датчик позицію», а 90% це запас лише для
        # правила «радар мав побачити, інакше трек хибний». На краю (90-100%) радар позицію дає, але це правило там не діє.
        seen = np.hypot(dx, dy) <= s.max_range
        seen &= s.pd_at(np.hypot(dx, dy), rel) >= detection.PD_SEEN   # малий дрон радар ловить лише ближче
        if s.fov < 2 * np.pi - 1e-9:   # секторний датчик бачить лише в межах свого кута огляду
            off = np.abs((np.arctan2(-dy, -dx) - s.heading + np.pi) % (2 * np.pi) - np.pi)
            seen &= off <= s.fov / 2
        band = None
        if s.vfov < np.pi - 1e-9 and seen.any():
            if terrain is not None and cell_ground is None:
                cell_ground = terrain.elevation(cx, cy)
            band = _beam_band(s, np.hypot(dx, dy), terrain, cell_ground)
        if floor and s.label in ("radar", "rf") and seen.any():   # до відсіву за target_alt: поріг від нього не залежить
            reach = np.flatnonzero(seen)
            alt = np.zeros(len(reach)) if los is None else los.min_visible_alt(s.pos, cx[reach], cy[reach])
            if band is not None:   # нижче нижнього краю променя не видно; вище верхнього теж: тоді з цієї висоти не видно взагалі
                alt = np.maximum(alt, band[0][reach])
                alt = np.where(alt > band[1][reach], np.inf, alt)
            lowest[reach] = np.minimum(lowest[reach], alt)
        if band is not None:
            seen &= (band[0] <= target_alt) & (target_alt <= band[1])
        if los is not None and s.label in ("radar", "rf") and seen.any():
            idx = np.flatnonzero(seen)
            seen[idx] = los.visible(s.pos, cx[idx], cy[idx], target_alt)
        seen_by.append(seen.copy())
        if s.kind == "radar":
            radars += seen
        else:
            bearings.append((seen, np.arctan2(dy, dx)))
            rf |= seen & (s.label == "rf")
    triangulated = np.zeros(n, bool)
    for i in range(len(bearings)):
        for j in range(i + 1, len(bearings)):
            diff = np.abs((bearings[i][1] - bearings[j][1] + np.pi) % (2 * np.pi) - np.pi)
            triangulated |= bearings[i][0] & bearings[j][0] & (np.minimum(diff, np.pi - diff) >= MIN_CROSS)
    any_bearing = np.zeros(n, bool)
    for seen, _ in bearings:
        any_bearing |= seen

    cls = np.full(n, BLIND)
    cls[any_bearing | triangulated] = WEAK
    cls[radars >= 1] = GOOD
    cls[(radars >= 1) & (triangulated | (radars >= 2)) & rf] = STRONG
    stats = {name: round(float(np.mean(cls == k)) * 100, 1) if n else 0.0 for k, name in enumerate(CLASS_NAMES)}
    stats["total"] = n
    stats["ident"] = round(float(np.mean(rf)) * 100, 1) if n else 0.0   # частка зони, де RF може визначити модель дрона
    return {"cell": size, "cells": [[int(a), int(b), int(c)] for a, b, c in zip(ix, iy, cls, strict=True)],
            **_los_info(los), "target_alt_m": target_alt, "target": target, "stats": stats, **(_floor_info(lowest) if floor else {}),
            **({"accuracy": _accuracy_info(*acc.position_sigma(sensors, seen_by, cx, cy, target_alt, rel))} if accuracy else {})}
