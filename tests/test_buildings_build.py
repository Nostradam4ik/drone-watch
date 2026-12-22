"""Справжні архіви PMTiles з малими векторними тайлами без мережі."""
import gzip
import os

import pytest

from dronewatch.service.buildings_build import extract

try:
    from pmtiles.tile import Compression, TileType, zxy_to_tileid
    from pmtiles.writer import Writer
except ImportError:
    if os.environ.get("DW_REQUIRE_MAP"):
        raise
    pytest.skip("pip install -e '.[map]'", allow_module_level=True)


def _field(number, data):
    # У цьому маленькому MVT усі довжини полів уміщаються в один байт varint.
    assert len(data) < 128
    return bytes([number << 3 | 2, len(data)]) + data


def _tile(layer, *heights):
    # MVT v2, extent 4096. Один ключ height, значення uint за індексом тега.
    body = b"\x78\x02" + _field(1, layer) + _field(3, b"height")
    index = 0
    for i, height in enumerate(heights):
        # MoveTo, LineTo (три сторони квадрата), ClosePath. Зсуви у ZigZag.
        geometry = bytes([9, 2 + 40 * i, 2, 26, 20, 0, 0, 20, 19, 0, 15])
        feature = b"\x18\x03" + _field(4, geometry)
        if height is not None:
            body += _field(4, bytes([5 << 3, height]))
            feature += _field(2, bytes([0, index]))
            index += 1
        body += _field(2, feature)
    return _field(3, body)


def _archive(tmp_path, tiles, compression=Compression.NONE):
    path = tmp_path / "buildings.pmtiles"
    with path.open("wb") as stream:
        writer = Writer(stream)
        for coords, tile in tiles:
            data = gzip.compress(tile) if compression == Compression.GZIP else tile
            writer.write_tile(zxy_to_tileid(*coords), data)
        writer.finalize({"tile_type": TileType.MVT, "tile_compression": compression}, {})
    return path


@pytest.mark.parametrize("compression", [Compression.NONE, Compression.GZIP])
def test_extract_buildings_and_skip_unrelated_layer(tmp_path, compression):
    path = _archive(tmp_path, [
        ((2, 0, 0), _tile(b"buildings", 12, None, 25)),
        ((2, 1, 0), _tile(b"landuse", 44)),
    ], compression)
    result = extract(path, default_height=7.5)
    assert len(result["starts"]) - 1 == 3
    assert result["height"].tolist() == [12, 7.5, 25]
    assert result["assumed"].tolist() == [7.5]


def test_extract_ignores_buildings_below_max_zoom(tmp_path):
    path = _archive(tmp_path, [
        ((1, 0, 0), _tile(b"buildings", 42)),
        ((2, 0, 0), _tile(b"buildings", 16)),
    ])
    assert extract(path)["height"].tolist() == [16]


def test_no_buildings_keeps_empty_layer_message(tmp_path):
    path = _archive(tmp_path, [((2, 0, 0), _tile(b"landuse", 12))])
    with pytest.raises(SystemExit, match="немає будівель"):
        extract(path)


def test_truncated_gzip_reports_read_error(tmp_path):
    path = _archive(tmp_path, [((2, 0, 0), _tile(b"buildings", 12))], Compression.GZIP)
    path.write_bytes(path.read_bytes()[:-4])
    with pytest.raises(SystemExit, match="не вдалося прочитати PMTiles"):
        extract(path)


@pytest.mark.parametrize("data", [b"", b"not an archive", b"PMTiles"])
def test_broken_archive_reports_read_error(tmp_path, data):
    path = tmp_path / "broken.pmtiles"
    path.write_bytes(data)
    with pytest.raises(SystemExit, match="не вдалося прочитати PMTiles"):
        extract(path)
