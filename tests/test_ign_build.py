"""dronewatch-ign: земля й висоти будинків з IGN LiDAR HD. Мережі в тестах нема: сервер WMS підмінений функцією висоти."""
import http.client
import math
import urllib.error
import urllib.parse

import numpy as np
import pytest

from dronewatch.service import ign_build
from dronewatch.service.mapbuild import bbox, tile_xy
from dronewatch.service.occlusion import Buildings
from dronewatch.service.terrain import Terrain

ORIGIN = (48.8584, 2.2945)
HALF_M = 20037508.342789244


def query(url):
    return {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).items()}


def server(mnt=lambda x, y: np.full(x.shape, 50.0), mns=lambda x, y: np.full(x.shape, 50.0), log=None):
    """Підміна WMS: значення в центрах пікселів як функції меркаторських x, y; північний рядок першим, як у IGN."""
    def fetch(url):
        q = query(url)
        if log is not None:
            log.append(q)
        x0, y0, x1, y1 = (float(v) for v in q["BBOX"].split(","))
        w, h = int(q["WIDTH"]), int(q["HEIGHT"])
        x = x0 + (np.arange(w) + 0.5) * (x1 - x0) / w
        y = y1 - (np.arange(h) + 0.5) * (y1 - y0) / h
        gx, gy = np.meshgrid(x, y)
        fn = mnt if "_MNT_" in q["LAYERS"] else mns
        return fn(gx, gy).astype("<f4").tobytes()
    return fetch


# ---------- сітка, скачування, файл землі ----------
def test_grid_covers_the_requested_square():
    g = ign_build.grid_for(*ORIGIN, 3.0)
    west, south, east, north = bbox(*ORIGIN, 3.0)
    for lon, lat in ((west, south), (west, north), (east, south), (east, north)):
        x, y = tile_xy(lon, lat, g.zoom)
        assert g.x0 <= x < g.x0 + g.nx
        assert g.y0 <= y < g.y0 + g.ny


def test_raster_is_assembled_from_requests_with_north_on_top():
    g = ign_build.grid_for(*ORIGIN, 3.0)
    log = []
    a = ign_build.fetch_raster(g, "MNT", server(mnt=lambda x, y: (y - 6_000_000) / 100, log=log))
    assert a.shape == (g.ny * 256, g.nx * 256)
    assert a[0, 0] > a[-1, 0]
    step = 2 * HALF_M / 2 ** g.zoom / 256 / 100
    assert np.diff(a[:, 0]) == pytest.approx(-step, abs=0.01)   # без швів між запитами
    assert all(int(q["WIDTH"]) <= 1024 and int(q["HEIGHT"]) <= 1024 and q["CRS"] == "EPSG:3857" for q in log)


def test_ground_file_is_readable_by_terrain(tmp_path):
    g = ign_build.grid_for(*ORIGIN, 1.0)
    mnt = ign_build.fetch_raster(g, "MNT", server())
    np.savez_compressed(tmp_path / "dem.npz", **ign_build.ground_file(g, mnt))
    terrain = Terrain.load(tmp_path / "dem.npz", ORIGIN)
    assert float(terrain.elevation(np.array(0.0), np.array(0.0))) == pytest.approx(50.0)


def test_missing_ground_stops_with_error():
    g = ign_build.grid_for(*ORIGIN, 1.0)
    mnt = ign_build.fetch_raster(g, "MNT", server())
    mnt[10, 10] = np.nan
    with pytest.raises(ign_build.IgnError):
        ign_build.ground_file(g, mnt)


@pytest.mark.parametrize("value", [-9999.0, 20000.0, math.inf])
def test_impossible_values_are_marked_missing(value):
    g = ign_build.grid_for(*ORIGIN, 1.0)
    a = ign_build.fetch_raster(g, "MNT", server(mnt=lambda x, y: np.full(x.shape, value)))
    assert np.isnan(a).all()


def test_short_or_xml_answer_stops_with_error():
    g = ign_build.grid_for(*ORIGIN, 1.0)
    with pytest.raises(ign_build.IgnError):
        ign_build.fetch_raster(g, "MNT", lambda url: b"<ServiceExceptionReport/>")


# ---------- висоти будинків ----------
GRID = ign_build.grid_for(*ORIGIN, 0.5)
SHAPE = (GRID.ny * 256, GRID.nx * 256)


def lonlat(col, row):
    """Піксель сітки GRID -> (lon, lat), обернене до Terrain._pixels."""
    n = 2.0 ** GRID.zoom * 256
    lon = (GRID.x0 * 256 + col) / n * 360 - 180
    lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (GRID.y0 * 256 + row) / n))))
    return lon, lat


def buildings(*boxes, height=10.0, min_height=0.0):
    """Вміст файлу будинків із прямокутників (col0, row0, col1, row1) у пікселях сітки."""
    rings = [np.array([lonlat(c0, r0), lonlat(c1, r0), lonlat(c1, r1), lonlat(c0, r1)]) for c0, r0, c1, r1 in boxes]
    n = len(rings)
    return {"lonlat": np.vstack(rings), "starts": np.arange(n + 1, dtype=np.int64) * 4,
            "height": np.full(n, height, np.float32), "min_height": np.full(n, min_height, np.float32),
            "assumed": np.array([10.0], np.float32)}


def surfaces(*roofs):
    """MNT рівна 100 м; roofs: (col0, row0, col1, row1, висота над землею)."""
    mnt = np.full(SHAPE, 100.0, np.float32)
    mns = mnt.copy()
    for c0, r0, c1, r1, h in roofs:
        mns[r0:r1, c0:c1] = 100.0 + h
    return mnt, mns


def test_height_is_90th_percentile_of_roof_above_ground():
    mnt, mns = surfaces((100, 100, 110, 108, 8.0), (100, 108, 110, 110, 20.0))   # 80 % даху 8 м, 20 % 20 м
    new, changed, kept = ign_build.building_heights(buildings((100, 100, 110, 110)), GRID, mnt, mns)
    assert new["height"] == pytest.approx([20.0])
    assert (changed, kept) == (1, 0)


def test_footprint_smaller_than_a_pixel_uses_its_centre():
    mnt, mns = surfaces((200, 150, 201, 151, 15.0))
    new, _, _ = ign_build.building_heights(buildings((200.1, 150.1, 200.4, 150.4)), GRID, mnt, mns)
    assert new["height"] == pytest.approx([15.0])


def test_old_height_is_kept_without_data_outside_area_or_nearly_flat():
    mnt, mns = surfaces((300, 300, 310, 310, 1.5), (0, 0, 10, 10, 30.0))
    mns[100:110, 100:110] = np.nan
    data = buildings((100, 100, 110, 110), (-5, 0, 10, 10), (300, 300, 310, 310))
    new, changed, kept = ign_build.building_heights(data, GRID, mnt, mns)
    assert new["height"] == pytest.approx([10.0, 10.0, 10.0])
    assert (changed, kept) == (0, 3)


def test_min_height_not_below_new_height_becomes_zero():
    mnt, mns = surfaces((100, 100, 110, 110, 8.0))
    new, _, _ = ign_build.building_heights(buildings((100, 100, 110, 110), height=15.0, min_height=12.0), GRID, mnt, mns)
    assert new["height"] == pytest.approx([8.0])
    assert new["min_height"] == pytest.approx([0.0])


def test_input_is_not_modified():
    mnt, mns = surfaces((100, 100, 110, 110, 25.0))
    data = buildings((100, 100, 110, 110), height=15.0, min_height=30.0)
    new, _, _ = ign_build.building_heights(data, GRID, mnt, mns)
    assert data["height"] == pytest.approx([15.0])
    assert data["min_height"] == pytest.approx([30.0])
    assert data["assumed"] == pytest.approx([10.0])
    assert new["assumed"] == pytest.approx([0.0])   # увесь будинок з IGN


# ---------- команда ----------
def run(tmp_path, *extra, fetch=None, radius="1"):
    src = tmp_path / "buildings.npz"
    if not src.exists():
        g = ign_build.grid_for(*ORIGIN, 1.0)
        col, row = (tile_xy(ORIGIN[1], ORIGIN[0], g.zoom)[0] - g.x0) * 256 + 10, 300
        n = 2.0 ** g.zoom * 256
        ring = np.array([[(g.x0 * 256 + c) / n * 360 - 180,
                          math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (g.y0 * 256 + r) / n))))]
                         for c, r in ((col, row), (col + 8, row), (col + 8, row + 8), (col, row + 8))])
        np.savez_compressed(src, lonlat=ring, starts=np.array([0, 4]), height=np.array([10.0], np.float32),
                            min_height=np.array([0.0], np.float32), assumed=np.array([10.0], np.float32))
    argv = ["--lat", str(ORIGIN[0]), "--lon", str(ORIGIN[1]), "--radius-km", radius, "--buildings", str(src),
            "--out-dem", str(tmp_path / "out" / "dem.npz"), "--out-buildings", str(tmp_path / "out" / "bld.npz"), *extra]
    return ign_build.main(argv, fetch=fetch or server(mns=lambda x, y: np.full(x.shape, 75.0)))


def test_command_writes_both_files(tmp_path, capsys):
    assert run(tmp_path) == 0
    assert float(Terrain.load(tmp_path / "out" / "dem.npz", ORIGIN).elevation(np.array(0.0), np.array(0.0))) == pytest.approx(50.0)
    built = Buildings.load(tmp_path / "out" / "bld.npz", ORIGIN)
    assert built.height == pytest.approx([25.0])
    assert built.assumed_height == 0.0   # усі будинки з висотою IGN: припущених 10 м не лишилось
    out = capsys.readouterr().out
    assert "змінено 1" in out
    assert "лишилось 0" in out
    assert "(0, 0)" in out
    assert "датчики" in out


def test_command_writes_nothing_on_error(tmp_path, capsys):
    assert run(tmp_path, fetch=server(mnt=lambda x, y: np.full(x.shape, -9999.0))) == 2
    assert not (tmp_path / "out").exists()
    assert "IGN" in capsys.readouterr().err


@pytest.mark.parametrize("option", ["--out-buildings", "--out-dem"])
def test_command_refuses_to_overwrite_the_input(tmp_path, option):
    run(tmp_path, radius="9")   # лише щоб створити вхідний файл
    before = (tmp_path / "buildings.npz").read_bytes()
    assert run(tmp_path, option, str(tmp_path / "buildings.npz")) == 2
    assert (tmp_path / "buildings.npz").read_bytes() == before


@pytest.mark.parametrize("radius", ["6.5", "0", "-1", "nan"])
def test_bad_radius_is_refused_before_downloading(tmp_path, radius):
    calls = []
    assert run(tmp_path, radius=radius, fetch=calls.append) == 2
    assert calls == []


def test_missing_or_broken_buildings_file_is_refused_before_downloading(tmp_path):
    calls = []
    (tmp_path / "broken.npz").write_bytes(b"not a zip")
    for name in ("absent.npz", "broken.npz"):
        assert run(tmp_path, "--buildings", str(tmp_path / name), fetch=calls.append) == 2
    assert calls == []


def test_old_height_is_kept_when_less_than_half_of_the_roof_has_data():
    """Кілька вцілілих пікселів на краю даху не мають права «присадити» високий будинок."""
    mnt, mns = surfaces((100, 100, 110, 110, 4.0))
    mns[100:110, 100:106] = np.nan   # даних нема на 60 % контуру
    new, changed, kept = ign_build.building_heights(buildings((100, 100, 110, 110), height=25.0), GRID, mnt, mns)
    assert new["height"] == pytest.approx([25.0])
    assert (changed, kept) == (0, 1)


def test_failed_replacement_never_leaves_new_ground_with_old_buildings_or_temp_files(tmp_path, monkeypatch):
    """Нова гола земля зі старими висотами будинків це гірша з двох сумішей, тож будинки замінюються першими."""
    from pathlib import Path
    real = Path.replace
    done = []

    def replace(self, target):
        if done:
            raise PermissionError("файл зайнятий")
        done.append(Path(target).name)
        return real(self, target)

    monkeypatch.setattr(Path, "replace", replace)
    assert run(tmp_path) == 2
    assert done == ["bld.npz"]
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == ["bld.npz"]


def test_summary_says_what_happens_to_the_tracker_outside_the_area(tmp_path, capsys):
    assert run(tmp_path) == 0
    assert "пласк" in capsys.readouterr().out


# ---------- дрібниці: обірване скачування, припущена висота, перевірка --config ----------
class FakeResponse:
    def __init__(self, error=None, body=b"ok"):
        self.error, self.body = error, body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        if self.error:
            raise self.error
        return self.body


def test_cut_download_is_retried_then_reported_without_traceback(monkeypatch):
    calls = []

    def urlopen(req, timeout):
        calls.append(1)
        return FakeResponse(http.client.IncompleteRead(b"ab", 10)) if len(calls) < 3 else FakeResponse()

    monkeypatch.setattr(ign_build.urllib.request, "urlopen", urlopen)
    assert ign_build._download("https://example.invalid/x") == b"ok"
    assert len(calls) == 3
    monkeypatch.setattr(ign_build.urllib.request, "urlopen", lambda req, timeout: FakeResponse(http.client.IncompleteRead(b"", 1)))
    with pytest.raises(ign_build.IgnError, match="IGN"):
        ign_build._download("https://example.invalid/x")


def test_assumed_height_stays_while_some_building_keeps_its_old_height():
    mnt, mns = surfaces((100, 100, 110, 110, 4.0))
    mns[100:110, 100:106] = np.nan
    new, changed, kept = ign_build.building_heights(buildings((100, 100, 110, 110), height=25.0), GRID, mnt, mns)
    assert (changed, kept) == (0, 1)
    assert new["assumed"] == pytest.approx([10.0])


CONFIG = """origin: {{lat: {lat}, lon: {lon}}}
sensors:
  - {{id: r1, type: radar, position: [{x}, {y}], max_range: 1000}}
zones:
  - {{name: z, radius_m: {r}, level: WARNING, center: [0, 0]}}
"""


def config_file(tmp_path, x=100, y=200, r=300):
    path = tmp_path / "config.yaml"
    path.write_text(CONFIG.format(lat=ORIGIN[0], lon=ORIGIN[1], x=x, y=y, r=r), encoding="utf-8")
    return str(path)


def test_config_inside_the_square_is_accepted(tmp_path):
    assert run(tmp_path, "--config", config_file(tmp_path)) == 0


@pytest.mark.parametrize(("kwargs", "what"), [({"x": 5000}, "датчик r1"), ({"y": -5000}, "датчик r1"), ({"r": 5000}, "зона z")])
def test_config_outside_the_square_is_refused_before_downloading(tmp_path, capsys, kwargs, what):
    log = []
    assert run(tmp_path, "--config", config_file(tmp_path, **kwargs), fetch=server(log=log)) == 2
    assert log == []
    assert not (tmp_path / "out").exists()
    assert what in capsys.readouterr().err


def test_origin_of_config_far_from_the_centre_is_refused(tmp_path, capsys):
    path = tmp_path / "config.yaml"
    path.write_text(CONFIG.format(lat=ORIGIN[0] + 0.5, lon=ORIGIN[1], x=0, y=0, r=10), encoding="utf-8")
    assert run(tmp_path, "--config", str(path)) == 2
    assert "origin" in capsys.readouterr().err
