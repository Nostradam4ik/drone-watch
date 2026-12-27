"""Математика вирізання оффлайн-карти (без мережі й без бібліотеки pmtiles)."""
import math

import pytest

from dronewatch.service.mapbuild import bbox, tile_xy, tiles_in_bbox

EIFFEL = (48.8584, 2.2945)


def test_known_tile_of_the_eiffel_tower():
    assert tile_xy(EIFFEL[1], EIFFEL[0], 0) == (0, 0)
    x, y = tile_xy(EIFFEL[1], EIFFEL[0], 15)
    # еталон: стандартна формула slippy-map, x = (lon+180)/360 * 2^z, y = (1 - ln(tan(lat) + sec(lat)) / pi) / 2 * 2^z
    assert (x, y) == (16592, 11272)


def test_bbox_is_a_square_of_the_requested_size_around_the_point():
    west, south, east, north = bbox(*EIFFEL, 12.0)
    assert (south + north) / 2 == pytest.approx(EIFFEL[0]) and (west + east) / 2 == pytest.approx(EIFFEL[1])
    height_km = (north - south) * 111.32
    width_km = (east - west) * 111.32 * math.cos(math.radians(EIFFEL[0]))
    assert height_km == pytest.approx(24.0, rel=0.01) and width_km == pytest.approx(24.0, rel=0.01)


def test_tiles_cover_every_zoom_and_grow_four_fold():
    box = bbox(*EIFFEL, 12.0)
    tiles = tiles_in_bbox(box, 0, 15)
    assert {z for z, _, _ in tiles} == set(range(16))
    assert (0, 0, 0) in tiles
    per_zoom = {z: sum(1 for t in tiles if t[0] == z) for z in range(16)}
    assert per_zoom[15] > per_zoom[14] * 3 and 800 < per_zoom[15] < 1100
    assert len(tiles) == len(set(tiles))


def test_map_build_keeps_directories_but_releases_tile_bytes(tmp_path, monkeypatch):
    from io import BytesIO

    pytest.importorskip("pmtiles")
    from pmtiles.reader import MemorySource, Reader
    from pmtiles.tile import Compression, TileType
    from pmtiles.writer import Writer

    from dronewatch.service import mapbuild

    raw = BytesIO()
    writer = Writer(raw)
    for i in range(5):
        writer.write_tile(i, bytes([i]) * 50_000)
    writer.finalize({"tile_type": TileType.MVT, "tile_compression": Compression.NONE}, {})
    data = raw.getvalue()
    source = mapbuild.RangeSource("offline")
    monkeypatch.setattr(source, "_fetch", lambda offset, length: data[offset:offset + length])
    monkeypatch.setattr(mapbuild, "RangeSource", lambda url: source)
    out = tmp_path / "cut.pmtiles"
    assert mapbuild.build("offline", out, (-10, -10, 10, 10), 0, 1, workers=2) == 5
    reader = Reader(MemorySource(out.read_bytes()))
    assert reader.get(0, 0, 0) == bytes(50_000)
    cached_bytes = sum(map(len, source.cache.values()))
    assert 0 < cached_bytes < 50_000

    def fail(offset, length):
        if length == 50_000:
            raise OSError("interrupted")
        return data[offset:offset + length]

    previous = out.read_bytes()
    monkeypatch.setattr(source, "_fetch", fail)
    with pytest.raises(OSError, match="interrupted"):
        mapbuild.build("offline", out, (-10, -10, 10, 10), 0, 1, workers=2)
    assert out.read_bytes() == previous
