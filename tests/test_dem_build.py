"""Тайл висот (PNG Terrarium) читається справжньою Pillow: без мережі, тайл робиться тут же. Pillow потрібна лише
інструментам карт (extra `map`), тож без цього тесту її оновлення (зокрема від Dependabot) ніхто б не перевірив."""

import io
import os
import urllib.request

import numpy as np
import pytest

from dronewatch.service import dem_build

try:
    from PIL import Image
except ImportError:
    if os.environ.get("DW_REQUIRE_MAP"):   # у CI пропуск = збій: інакше Pillow знову тихо лишиться неперевіреною
        raise
    pytest.skip("pip install -e '.[map]'", allow_module_level=True)

HEIGHTS = np.linspace(-40.0, 4800.0, dem_build.TILE ** 2).reshape(dem_build.TILE, dem_build.TILE)


def terrarium_png(heights: np.ndarray, mode: str = "RGB") -> bytes:
    v = np.round((heights + 32768.0) * 256.0).astype(np.int64)   # висота = R*256 + G + B/256 - 32768
    rgb = np.stack([v >> 16, (v >> 8) & 255, v & 255], axis=-1).astype(np.uint8)
    buf = io.BytesIO()
    Image.fromarray(rgb).convert(mode).save(buf, format="PNG")
    return buf.getvalue()


def serve(monkeypatch, body: bytes) -> None:
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout: io.BytesIO(body))


@pytest.mark.parametrize("mode", ["RGB", "RGBA"])
def test_a_downloaded_tile_is_read_as_metres(monkeypatch, mode):
    serve(monkeypatch, terrarium_png(HEIGHTS, mode))
    got = dem_build.fetch_tile(12, 1, 1)
    assert got.shape == HEIGHTS.shape
    assert np.abs(got - HEIGHTS).max() < 0.01


@pytest.mark.parametrize("body", [terrarium_png(HEIGHTS[:128, :128]), b"<html>error</html>"], ids=["wrong-size", "not-an-image"])
def test_a_bad_tile_is_refused_instead_of_becoming_terrain(monkeypatch, body):
    serve(monkeypatch, body)
    with pytest.raises(OSError, match="не вдалося отримати тайл"):
        dem_build.fetch_tile(12, 1, 1)
