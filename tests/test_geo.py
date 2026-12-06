"""Локальна проєкція WGS84: збіг з аналітичними радіусами кривизни, круговий перехід, однакові метри в Python і в браузері (Node)."""
import json
import math
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest

from dronewatch.geo import LocalFrame

PARIS = (48.8865, 2.3408)   # пл. Тертр
JS = Path(__file__).resolve().parent.parent / "src" / "dronewatch" / "service" / "static" / "app" / "geo.js"


def metres_per_degree(lat: float) -> tuple[float, float]:
    """(на градус широти, на градус довготи): стандартні ряди для довжини градуса на WGS84 (NGA), незалежні від коду в geo.py."""
    p = math.radians(lat)
    return (111132.954 - 559.822 * math.cos(2 * p) + 1.175 * math.cos(4 * p),
            111412.84 * math.cos(p) - 93.5 * math.cos(3 * p) + 0.118 * math.cos(5 * p))


def test_origin_is_zero_and_small_steps_match_curvature_radii():
    f = LocalFrame(PARIS)
    assert np.allclose(f.to_xy(PARIS[1], PARIS[0]), 0.0, atol=1e-6)
    m_lat, m_lon = metres_per_degree(PARIS[0])
    d = 1e-4   # ≈ 10 м
    east, north = f.to_xy(PARIS[1] + d, PARIS[0] + d)
    assert east == pytest.approx(d * m_lon, rel=1e-4) and north == pytest.approx(d * m_lat, rel=1e-4)


def test_paris_scale_differs_from_the_old_constant():
    m_lat, m_lon = metres_per_degree(PARIS[0])
    assert m_lat == pytest.approx(111_207.5, abs=1) and m_lon == pytest.approx(73_338, abs=1)   # стара константа: 111 320 і 73 198
    east, north = LocalFrame(PARIS).to_xy(PARIS[1] + 0.04, PARIS[0] + 0.03)   # ≈ 2,9 км на північний схід
    old = (0.04 * 111320 * math.cos(math.radians(PARIS[0])), 0.03 * 111320)
    assert math.hypot(east - old[0], north - old[1]) > 4   # стара константа розходилась на метри


@pytest.mark.parametrize("lat0", [0.0, 48.8865, -33.9, 69.6])
def test_round_trip_is_millimetres_within_five_km(lat0):
    f = LocalFrame((lat0, 20.0))
    rng = np.random.default_rng(1)
    x, y = rng.uniform(-5000, 5000, 200), rng.uniform(-5000, 5000, 200)
    xb, yb = f.to_xy(*f.to_lonlat(x, y))
    assert np.abs(xb - x).max() < 5e-3 and np.abs(yb - y).max() < 5e-3   # кривизна: точка на ≈2 м нижче еліпсоїда


def test_distances_between_points_are_true_distances():
    """Два градусних кроки на відомій відстані: 0,01° широти ≈ 1111,9 м у Парижі; кут між осями прямий."""
    f = LocalFrame(PARIS)
    lon, lat = f.to_lonlat(np.array([0.0, 0.0, 3000.0]), np.array([0.0, 3000.0, 0.0]))
    m_lat, m_lon = metres_per_degree(PARIS[0])
    assert (lat[1] - lat[0]) * m_lat == pytest.approx(3000, rel=2e-4)
    assert (lon[2] - lon[0]) * m_lon == pytest.approx(3000, rel=1e-3)
    assert abs(lon[1] - lon[0]) < 1e-6   # на північ довгота майже не змінюється


def test_accepts_scalars_and_arrays():
    f = LocalFrame(PARIS)
    x, y = f.to_xy(2.35, 48.89)
    assert np.ndim(x) == 0 and np.ndim(y) == 0
    lon, lat = f.to_lonlat(np.zeros((2, 3)), np.ones((2, 3)))
    assert lon.shape == (2, 3) and lat.shape == (2, 3)


@pytest.mark.skipif(shutil.which("node") is None, reason="потрібен Node")
def test_browser_module_gives_the_same_metres_as_python(tmp_path):
    f = LocalFrame(PARIS)
    rng = np.random.default_rng(2)
    x, y = rng.uniform(-4000, 4000, 50), rng.uniform(-4000, 4000, 50)
    lon, lat = f.to_lonlat(x, y)
    script = tmp_path / "check.mjs"   # .mjs: ES-модуль, а geo.js читаємо за повним шляхом
    script.write_text(
        f'import {{ makeFrame }} from "{JS.as_uri()}";\n'
        f'const f = makeFrame({PARIS[0]}, {PARIS[1]}), pts = {json.dumps(list(zip(x.tolist(), y.tolist(), lon.tolist(), lat.tolist())))};\n'
        'console.log(JSON.stringify(pts.map(([x, y, lo, la]) => [...f.toLL(x, y), ...f.toXY(lo, la)])));\n', encoding="utf-8")
    out = json.loads(subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60).stdout)
    got = np.array(out)
    assert np.abs(got[:, 0] - lon).max() < 1e-10 and np.abs(got[:, 1] - lat).max() < 1e-10   # градуси: ≈ 1e-5 м
    px, py = f.to_xy(lon, lat)
    assert np.abs(got[:, 2] - px).max() < 1e-6 and np.abs(got[:, 3] - py).max() < 1e-6
