#!/usr/bin/env python3
"""Витягує дерева й ліс із власного оффлайн-файлу PMTiles у .npz для перевірки «а якщо дерева затуляють».

    pip install -e ".[map]"
    dronewatch-trees --pmtiles data/map/paris.pmtiles --out data/map/trees.npz

Карта знає лише ДЕ дерева: окремі дерева це точки (шар pois, kind=tree), ліс це контури (шар landuse, kind forest і wood).
Висоти, ширини крони й щільності листя там немає. Тому це не дані про перешкоди, а припущення для гіршого випадку:
- окреме дерево це квадрат TREE_SIZE_M на TREE_SIZE_M;
- ліс суцільний за зовнішнім контуром (галявини ігноруються);
- чагарник (scrub) не береться: його висоту нема звідки взяти, а спільна з лісом була б явно завищеною;
- висоту задає сервіс (map.tree_height_m), у файлі її немає.
"""
import argparse
import gzip
import math
import sys
import zlib
from pathlib import Path
from typing import Any

import numpy as np

from dronewatch.service.buildings_build import _entries, _fields, _packed, _signed_area, _value, polygon_rings

TREE_SIZE_M = 5.0
WOOD_KINDS = ("forest", "wood")
M_PER_DEG = 111320.0
POINT, POLYGON = 1, 3


def _lonlat(pts: np.ndarray, z: int, tx: int, ty: int) -> np.ndarray:
    """Точки в частках тайла -> lon/lat."""
    n = 2.0 ** z
    lon = (tx + pts[:, 0]) / n * 360.0 - 180.0
    lat = np.degrees(np.arctan(np.sinh(math.pi * (1 - 2 * (ty + pts[:, 1]) / n))))
    return np.column_stack([lon, lat])


def _square(lon: float, lat: float) -> np.ndarray:
    dlat = TREE_SIZE_M / 2 / M_PER_DEG
    dlon = dlat / math.cos(math.radians(lat))
    return np.array([[lon - dlon, lat - dlat], [lon + dlon, lat - dlat], [lon + dlon, lat + dlat], [lon - dlon, lat + dlat]])


def tile_trees(tile: bytes, z: int, tx: int, ty: int) -> list[tuple[str, np.ndarray]]:
    """Дерева й ліс одного розпакованого тайла: (kind, контур lon/lat)."""
    out: list[tuple[str, np.ndarray]] = []
    for num, layer in _fields(tile):
        if num != 3:
            continue
        name, keys, values, feats, extent = "", [], [], [], 4096
        for ln, lv in _fields(layer):
            if ln == 1:
                name = lv.decode()
            elif ln == 2:
                feats.append(lv)
            elif ln == 3:
                keys.append(lv.decode())
            elif ln == 4:
                values.append(_value(lv))
            elif ln == 5:
                extent = lv
        if name not in ("pois", "landuse"):
            continue
        for f in feats:
            gtype, geom, tags = 0, [], []
            for fn, fv in _fields(f):
                if fn == 3:
                    gtype = fv
                elif fn == 4:
                    geom = _packed(fv)
                elif fn == 2:
                    tags = _packed(fv)
            kind = {keys[k]: values[v] for k, v in zip(tags[0::2], tags[1::2], strict=False)}.get("kind")
            if name == "pois" and kind == "tree" and gtype == POINT:
                x = y = 0
                for dx, dy in zip(geom[1::2], geom[2::2], strict=False):   # geom[0] це команда MoveTo з лічильником точок
                    x += (dx >> 1) ^ -(dx & 1)
                    y += (dy >> 1) ^ -(dy & 1)
                    if 0 <= x < extent and 0 <= y < extent:   # поза тайлом лежать копії точок сусіднього тайла
                        lon, lat = _lonlat(np.array([[x / extent, y / extent]]), z, tx, ty)[0]
                        out.append(("tree", _square(float(lon), float(lat))))
            elif name == "landuse" and kind in WOOD_KINDS and gtype == POLYGON:
                for ring in polygon_rings(geom):
                    if len(ring) >= 3 and _signed_area(ring) > 0:   # від'ємна площа це галявина всередині
                        out.append((str(kind), _lonlat(np.array(ring, float) / extent, z, tx, ty)))
    return out


def extract(pmtiles: Path, progress: Any = print) -> dict[str, np.ndarray]:
    try:
        from pmtiles.reader import MmapSource, deserialize_header
        from pmtiles.tile import Compression, MagicNumberNotFound, SpecVersionUnsupported
    except ImportError:
        raise SystemExit('потрібна бібліотека pmtiles: pip install -e ".[map]"') from None
    rings: list[np.ndarray] = []
    single = 0
    part = directory = "заголовок або каталог"
    try:
        with pmtiles.open("rb") as f:
            get = MmapSource(f)
            header = deserialize_header(get(0, 127))
            zmax = header["max_zoom"]
            gz = header["tile_compression"] == Compression.GZIP
            for (z, x, y), e in _entries(get, header):
                if z != zmax:
                    continue
                part = f"тайл {z}/{x}/{y}"
                raw = get(header["tile_data_offset"] + e.offset, e.length)
                if len(raw) != e.length:
                    raise EOFError
                for kind, ring in tile_trees(gzip.decompress(raw) if gz else raw, z, x, y):
                    rings.append(ring)
                    single += kind == "tree"
                part = directory
    except (MagicNumberNotFound, SpecVersionUnsupported, ValueError, IndexError, EOFError, OSError, zlib.error,
            ArithmeticError, RecursionError):
        raise SystemExit(f"не вдалося прочитати PMTiles: {pmtiles} ({part})") from None
    if not rings:
        raise SystemExit("у файлі карти немає ні дерев, ні лісу")
    progress(f"окремих дерев: {single}, контурів лісу: {len(rings) - single}; висоти в карті немає, її задає map.tree_height_m")
    starts = np.concatenate([[0], np.cumsum([len(r) for r in rings])]).astype(np.int64)
    zeros = np.zeros(len(rings), np.float32)
    return {"lonlat": np.vstack(rings).astype(np.float64), "starts": starts, "height": zeros, "min_height": zeros,
            "trees": np.array([1])}   # позначка: файл будинків сюди не підсунути


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Дерева й ліс з оффлайн-карти PMTiles для перевірки «а якщо дерева затуляють»")
    ap.add_argument("--pmtiles", type=Path, default=Path("data/map/paris.pmtiles"))
    ap.add_argument("--out", type=Path, default=Path("data/map/trees.npz"))
    a = ap.parse_args(argv)
    if not a.pmtiles.is_file():
        print(f"немає файлу {a.pmtiles}: спершу dronewatch-mapbuild", file=sys.stderr)
        return 2
    data = extract(a.pmtiles)
    a.out.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(a.out, **data)  # type: ignore[arg-type]
    print(f"записано {a.out} ({a.out.stat().st_size // 1024} КБ)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
