"""Карта «з якої висоти видно»: для кожної клітинки найменша висота цілі над землею, з якої її бачить радар або RF."""
import numpy as np
import pytest
from fastapi.testclient import TestClient

from dronewatch.fusion.sim import make_sensor
from dronewatch.service import config
from dronewatch.service.app import app, build_runtime
from dronewatch.service.coverage import FLOOR_CEIL_M, coverage
from dronewatch.service.dashboard_web import DashboardAccess
from dronewatch.service.occlusion import LineOfSight
from test_occlusion import WALL, box_buildings, hill, make_terrain


def floor_at(los, sensor, x, y) -> float:
    return float(los.min_visible_alt(np.array(sensor, float), np.array([float(x)]), np.array([float(y)]))[0])


def test_open_flat_ground_is_visible_from_the_ground():
    assert floor_at(LineOfSight(box_buildings(WALL)), (0, 0, 2), -200, 0) == 0.0


def test_behind_a_wall_the_floor_is_where_the_ray_just_clears_the_roof():
    # стіна 40 м на 100..120 м, датчик 2 м, ціль за 200 м: найгірше на ближньому краю: 2 + (40 - 2) / 0,5 = 78 м
    assert floor_at(LineOfSight(box_buildings(WALL)), (0, 0, 2), 200, 0) == pytest.approx(78, abs=4)


def test_a_mast_above_the_roof_removes_the_floor():
    assert floor_at(LineOfSight(box_buildings(WALL)), (0, 0, 90), 400, 0) == 0.0


@pytest.mark.parametrize("los", [LineOfSight(box_buildings(WALL)), LineOfSight(terrain=make_terrain(hill)),
                                 LineOfSight(box_buildings(WALL), make_terrain(hill))], ids=["buildings", "terrain", "both"])
def test_floor_agrees_with_the_line_of_sight_itself(los):
    """Трохи вище порога видно, трохи нижче не видно: інакше карта обіцяє не те, що рахує покриття."""
    sensor = np.array([0.0, 0.0, 3.0])
    cx, cy = (a.ravel() for a in np.meshgrid(np.arange(-450, 460, 90.0), np.arange(-180, 190, 90.0)))
    # по одній клітинці: крок уздовж променя залежить від найдальшої цілі в пачці, тож порівнюємо однакові виклики
    floor = np.array([floor_at(los, sensor, x, y) for x, y in zip(cx, cy, strict=True)])
    assert np.isfinite(floor).all() and (floor > 1).any()
    for i in range(len(cx)):
        one = (sensor, cx[i:i + 1], cy[i:i + 1])
        assert los.visible(*one, float(floor[i]) + 0.1)[0]
        if floor[i] > 0.5:
            assert not los.visible(*one, float(floor[i]) - 0.5)[0]


def test_outside_the_terrain_file_there_is_no_floor():
    los = LineOfSight(terrain=make_terrain(hill))
    assert floor_at(los, (0, 0, 3), 20_000, 0) == float("inf")
    assert floor_at(los, (20_000, 0, 3), 0, 0) == float("inf")


def test_a_building_floating_above_the_ground_is_treated_as_solid():
    """Під нависаючою частиною є щілина, але «видно з цієї висоти» мало б означати й усе, що вище: обіцяємо лише над дахом."""
    los = LineOfSight(box_buildings(WALL, min_height=30.0))
    assert floor_at(los, (0, 0, 2), 200, 0) == pytest.approx(78, abs=4)


def cell(r, x, y):
    s = r["cell"]
    return next(i for i, (a, b, _) in enumerate(r["cells"]) if (a, b) == (int(x // s), int(y // s)))


def test_coverage_reports_the_floor_per_cell_only_when_asked():
    sensors = [make_sensor("radar-mid", "r1", 0, 0)]
    los = LineOfSight(box_buildings(WALL))
    assert "floor" not in coverage(sensors, los=los)
    r = coverage(sensors, los=los, floor=True)
    assert len(r["floor"]) == len(r["cells"])
    assert r["floor"][cell(r, -300, 0)] == 0
    assert r["floor"][cell(r, 300, 0)] > 60
    assert sum(r["floor_stats"]) == pytest.approx(100.0, abs=0.5) and len(r["floor_stats"]) == 6


def test_the_best_of_radar_and_rf_wins_and_acoustic_does_not_count():
    los = LineOfSight(box_buildings(WALL))
    behind = coverage([make_sensor("radar-mid", "r1", 0, 0), make_sensor("acoustic", "ac1", 300, 0)], los=los, floor=True)
    assert behind["floor"][cell(behind, 300, 0)] > 60   # акустика поруч не знімає поріг
    helped = coverage([make_sensor("radar-mid", "r1", 0, 0), make_sensor("rf", "rf1", 300, 100)], los=los, floor=True)
    assert helped["floor"][cell(helped, 300, 0)] == 0


def test_a_cell_nobody_reaches_has_no_floor():
    r = coverage([make_sensor("acoustic", "ac1", 0, 0), make_sensor("acoustic", "ac2", 100, 0), make_sensor("radar-mid", "r1", 0, 0)],
                 los=LineOfSight(box_buildings((10, -2000, 12, 2000, FLOOR_CEIL_M * 3))), floor=True)
    i = cell(r, 300, 0)
    assert r["floor"][i] is None and r["floor_stats"][-1] > 0


def test_endpoint_returns_the_floor_on_request(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    app.state.runtime = build_runtime(config.Config(mode="demo", map=config.MapCfg(buildings=str(tmp_path / "n.npz"),
                                                                                  dem=str(tmp_path / "n2.npz"))))
    app.state.access = DashboardAccess()
    client = TestClient(app)
    assert "floor" not in client.get("/api/coverage").json()
    r = client.get("/api/coverage?floor=true").json()
    assert len(r["floor"]) == len(r["cells"]) and r["los"] is False
