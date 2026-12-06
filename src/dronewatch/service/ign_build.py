#!/usr/bin/env python3
"""Точна земля й висоти будинків з IGN LiDAR HD (лише Франція) для лінії видимості: два нові файли замість dem.npz і buildings.npz.

Джерело: Géoplateforme IGN, WMS, растри MNT (гола земля) і MNS (поверхня з дахами), ключ не потрібен. Робиться один раз там, де є
інтернет; сервісу під час роботи потрібен лише результат. Сервер IGN при цьому бачить, яка ділянка вас цікавить.

Нічого не вгадуємо: дірка в землі це помилка, а будинок без даних лишається зі своєю старою висотою.

    pip install -e .
    dronewatch-ign --lat 48.8584 --lon 2.2945 --radius-km 3      # data/map/dem-ign.npz і buildings-ign.npz

Далі в конфігу: map.dem і map.buildings на нові файли. Ділянка має містити origin конфігу (точку (0, 0)) і всі датчики.
"""
import argparse
import http.client
import math
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

import numpy as np
from numpy.typing import NDArray

from dronewatch.geo import LocalFrame
from dronewatch.service.mapbuild import bbox, tile_xy
from dronewatch.service.occlusion import _inside
from dronewatch.service.terrain import TILE

URL = "https://data.geopf.fr/wms-r"
LAYER = "IGNF_LIDAR-HD_{kind}_ELEVATION.ELEVATIONGRIDCOVERAGE.WGS84G"
USER_AGENT = "dronewatch-ign"   # без жодних відомостей про користувача чи проєкт: лише назва інструмента
ZOOM = 15                       # ~3 м на піксель на широті Парижа
ROOF_PERCENTILE = 90            # майже найвища точка даху: з медіаною карта частіше обіцяла «видно» там, де закрито
MIN_ROOF_M = 2.0                # нижче цього будинок, схоже, зʼявився після зйомки: лишаємо стару висоту
MIN_DATA_SHARE = 0.5            # менше пікселів контуру з даними: кілька крайових не мають права «присадити» будинок
BLOCK_TILES = 4                 # один запит не більший за 4x4 тайли (сервер приймає до 5010 пікселів)
DEFAULT_RADIUS_KM = 3.0
MAX_RADIUS_KM = 6.0
HALF_M = 20037508.342789244     # пів-ширини світу у веб-меркаторі, м

Fetcher = Callable[[str], bytes]
Arr = NDArray[np.float32]


class IgnError(Exception):
    """Даних бракує або сервер відповів не тим: файли не пишемо."""


class Grid(NamedTuple):
    """Прямокутник тайлів веб-меркатора: кут (x0, y0) і розмір (nx, ny)."""
    zoom: int
    x0: int
    y0: int
    nx: int
    ny: int


def grid_for(lat: float, lon: float, radius_km: float, zoom: int = ZOOM) -> Grid:
    west, south, east, north = bbox(lat, lon, radius_km)
    x0, y1 = tile_xy(west, south, zoom)
    x1, y0 = tile_xy(east, north, zoom)
    return Grid(zoom, x0, y0, x1 - x0 + 1, y1 - y0 + 1)


def _download(url: str) -> bytes:
    last: Exception | None = None
    for _ in range(4):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return bytes(r.read())
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as e:   # IncompleteRead це HTTPException
            last = e
    raise IgnError(f"не вдалося отримати дані IGN: {last}")


def fetch_raster(grid: Grid, kind: str, fetch: Fetcher = _download) -> Arr:
    """Растр MNT чи MNS на всю сітку, північний рядок першим. Неможливі значення (немає даних: -9999) стають NaN."""
    size = 2 * HALF_M / 2 ** grid.zoom   # сторона тайла, м
    out = np.zeros((grid.ny * TILE, grid.nx * TILE), np.float32)
    for ty in range(0, grid.ny, BLOCK_TILES):
        for tx in range(0, grid.nx, BLOCK_TILES):
            nx, ny = min(BLOCK_TILES, grid.nx - tx), min(BLOCK_TILES, grid.ny - ty)
            west = -HALF_M + (grid.x0 + tx) * size
            north = HALF_M - (grid.y0 + ty) * size
            width, height = nx * TILE, ny * TILE
            query = {"SERVICE": "WMS", "VERSION": "1.3.0", "REQUEST": "GetMap", "STYLES": "", "FORMAT": "image/x-bil;bits=32",
                     "LAYERS": LAYER.format(kind=kind), "CRS": "EPSG:3857",
                     "BBOX": f"{west},{north - ny * size},{west + nx * size},{north}", "WIDTH": width, "HEIGHT": height}
            body = fetch(f"{URL}?{urllib.parse.urlencode(query)}")
            if len(body) != width * height * 4:
                raise IgnError(f"IGN відповів не растром ({len(body)} байтів): {body[:200]!r}")
            out[ty * TILE:ty * TILE + height, tx * TILE:tx * TILE + width] = np.frombuffer(body, "<f4").reshape(height, width)
    with np.errstate(invalid="ignore"):
        out[~(np.isfinite(out) & (out > -500) & (out < 9000))] = np.nan
    return out


def ground_file(grid: Grid, mnt: Arr) -> dict[str, np.ndarray]:
    """Вміст файлу рельєфу того самого формату, що й від dronewatch-dem (читає Terrain.load)."""
    holes = int(np.isnan(mnt).sum())
    if holes:
        raise IgnError(f"у {holes / mnt.size:.2%} ділянки IGN не має даних про землю (поза Францією?): землю не вгадуємо")
    return {"elev": mnt, "zoom": np.array([grid.zoom]), "tile0": np.array([grid.x0, grid.y0])}


def building_heights(data: dict[str, np.ndarray], grid: Grid, mnt: Arr, mns: Arr) -> tuple[dict[str, np.ndarray], int, int]:
    """Копія вмісту файлу будинків із висотами з IGN: (дані, скільки змінено, скільки лишилось зі старою висотою)."""
    n = 2.0 ** grid.zoom * TILE
    lon, lat = data["lonlat"][:, 0], data["lonlat"][:, 1]
    px = (lon + 180.0) / 360.0 * n - grid.x0 * TILE   # та сама проєкція, що й у Terrain._pixels
    py = (1.0 - np.arcsinh(np.tan(np.radians(lat))) / math.pi) / 2.0 * n - grid.y0 * TILE
    xy = np.column_stack([px, py]).astype(np.float32)   # пікселі в межах сітки: float32 дає частки сантиметра
    starts = data["starts"]
    lo = starts[:-1]
    x0, x1 = np.minimum.reduceat(px, lo), np.maximum.reduceat(px, lo)
    y0, y1 = np.minimum.reduceat(py, lo), np.maximum.reduceat(py, lo)
    rows, cols = mnt.shape
    above = np.maximum(mns - mnt, 0.0)   # NaN, де бракує будь-якого з двох растрів
    height = data["height"].copy()
    min_height = data["min_height"].copy()
    changed = 0
    for b in np.flatnonzero((x0 >= 0) & (y0 >= 0) & (x1 <= cols) & (y1 <= rows)):
        i0, i1 = int(x0[b]), min(cols, int(x1[b]) + 1)
        j0, j1 = int(y0[b]), min(rows, int(y1[b]) + 1)
        inside = _inside(xy[starts[b]:starts[b + 1]], np.arange(i0, i1)[:, None] + 0.5, np.arange(j0, j1)[None, :] + 0.5).T
        if inside.any():
            values = above[j0:j1, i0:i1][inside]
        else:   # контур менший за піксель: беремо піксель під центром
            ci, cj = min(cols - 1, int((x0[b] + x1[b]) / 2)), min(rows - 1, int((y0[b] + y1[b]) / 2))
            values = above[cj:cj + 1, ci:ci + 1].ravel()
        total = values.size
        values = values[np.isfinite(values)]
        if not len(values) or len(values) < MIN_DATA_SHARE * total:
            continue
        roof = float(np.percentile(values, ROOF_PERCENTILE))
        if roof < MIN_ROOF_M:
            continue
        height[b] = roof
        if min_height[b] >= roof:
            min_height[b] = 0.0
        changed += 1
    out = {**data, "height": height, "min_height": min_height}
    if "assumed" in data and changed == len(height):   # кожен будинок має висоту з IGN: припущеної 10 м більше нема ніде
        out["assumed"] = np.zeros_like(data["assumed"])
    return out, changed, len(height) - changed


def _load_buildings(path: Path) -> dict[str, np.ndarray]:
    try:
        with np.load(path) as z:
            data = {k: z[k] for k in z.files}
        starts, count = data["starts"], len(data["height"])
        if len(starts) != count + 1 or starts[-1] != len(data["lonlat"]) or len(data["min_height"]) != count:
            raise ValueError("довжини масивів не сходяться")
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as e:
        raise IgnError(f"{path}: не вдалося прочитати файл будинків (його робить dronewatch-buildings): {e}") from None
    return data


def _outside_area(cfg_path: Path, lat: float, lon: float, radius_km: float) -> list[str]:
    """Що з конфігу не вміщується в квадрат: початок координат, датчики, зони (з радіусом). Порожній список = усе всередині."""
    from dronewatch.service.config import load  # лише для --config: решті команди конфіг не потрібен
    cfg = load(cfg_path)
    west, south, east, north = bbox(lat, lon, radius_km)
    frame = LocalFrame((cfg.origin.lat, cfg.origin.lon))

    def inside(x: float, y: float, margin: float = 0.0) -> bool:
        # квадрат на карті в градусах, тож точку з відступом margin переводимо в довготу й широту чотирма крайніми точками
        corners = [(x + dx, y + dy) for dx in (-margin, margin) for dy in (-margin, margin)]
        lo, la = frame.to_lonlat(np.array([c[0] for c in corners]), np.array([c[1] for c in corners]))
        return bool(south <= la.min() and la.max() <= north and west <= lo.min() and lo.max() <= east)

    bad = [] if inside(0.0, 0.0) else ["origin"]
    bad += [f"датчик {s.id}" for s in cfg.sensors if not inside(s.position[0], s.position[1])]
    bad += [f"зона {z.name}" for z in cfg.zones if not inside(z.center[0], z.center[1], z.radius_m)]
    return bad


def _save(path: Path, data: dict[str, np.ndarray]) -> Path:
    """Пише поруч із ціллю в тимчасовий файл і повертає його шлях: перейменування лише коли обидва записані."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part.npz")
    np.savez_compressed(tmp, **data)  # type: ignore[arg-type]
    return tmp


def main(argv: list[str] | None = None, fetch: Fetcher | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):   # Windows: у каналі кодування за замовчуванням не вміє українську
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(prog="dronewatch-ign",
                                 description="Земля й висоти будинків з IGN LiDAR HD (лише Франція) для лінії видимості")
    ap.add_argument("--lat", type=float, required=True, help="широта центру ділянки")
    ap.add_argument("--lon", type=float, required=True, help="довгота центру ділянки")
    ap.add_argument("--radius-km", type=float, default=DEFAULT_RADIUS_KM, help=f"пів-сторони квадрата, км (до {MAX_RADIUS_KM:g})")
    ap.add_argument("--buildings", type=Path, default=Path("data/map/buildings.npz"), help="файл від dronewatch-buildings")
    ap.add_argument("--config", type=Path,
                    help="конфіг сервісу: до скачування перевірити, що origin, датчики й зони (з радіусом) лежать у квадраті")
    ap.add_argument("--out-dem", type=Path, default=Path("data/map/dem-ign.npz"))
    ap.add_argument("--out-buildings", type=Path, default=Path("data/map/buildings-ign.npz"))
    a = ap.parse_args(argv)
    temps: list[Path] = []
    try:
        if not 0 < a.radius_km <= MAX_RADIUS_KM:
            raise IgnError(f"--radius-km: більше 0 і не більше {MAX_RADIUS_KM:g}")
        if not (-85 <= a.lat <= 85 and -180 <= a.lon <= 180):
            raise IgnError("--lat/--lon поза межами")
        outputs = {a.out_dem.resolve(), a.out_buildings.resolve()}
        if len(outputs) < 2 or a.buildings.resolve() in outputs:
            raise IgnError("вихідні файли мають бути різні й не збігатися з --buildings")
        if a.config is not None:
            bad = _outside_area(a.config, a.lat, a.lon, a.radius_km)
            if bad:
                raise IgnError(f"поза квадратом (центр {a.lat}, {a.lon}, пів-сторони {a.radius_km:g} км): {', '.join(bad)}; "
                               "змініть --lat/--lon чи --radius-km (до " f"{MAX_RADIUS_KM:g}) або приберіть те, що не потрібне")
        data = _load_buildings(a.buildings)
        grid = grid_for(a.lat, a.lon, a.radius_km)
        mnt = fetch_raster(grid, "MNT", fetch or _download)
        ground = ground_file(grid, mnt)   # дірка в землі зупиняє ще до скачування MNS
        mns = fetch_raster(grid, "MNS", fetch or _download)
        built, changed, kept = building_heights(data, grid, mnt, mns)
        # будинки замінюються першими: якщо друга заміна зірветься, лишаться вищі будинки на старій землі, а не гірша суміш
        # «гола земля IGN під старими висотами», з якою карта частіше обіцяє «видно» там, де закрито
        parts = [(a.out_buildings, built), (a.out_dem, ground)]
        for path, content in parts:
            temps.append(_save(path, content))
        for tmp, (path, _) in zip(temps, parts, strict=True):
            tmp.replace(path)
    except (IgnError, OSError) as e:
        print(f"помилка: {e}", file=sys.stderr)
        return 2
    finally:
        for tmp in temps:
            tmp.unlink(missing_ok=True)
    print(f"записано {a.out_dem} і {a.out_buildings}")
    print(f"будинки: висоту з IGN змінено {changed}, зі старою висотою лишилось {kept} (разом з усіма поза ділянкою)")
    print(f"далі: map.dem і map.buildings у конфігу на ці файли. Квадрат зі стороною {2 * a.radius_km:g} км навколо "
          f"{a.lat}, {a.lon} має містити origin конфігу (точку (0, 0)) і всі датчики та зони: поза ним видимість закрита, "
          "а без origin чи датчика трекер вважає землю пласкою")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
