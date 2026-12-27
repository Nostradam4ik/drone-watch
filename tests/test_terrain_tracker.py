"""Рельєф у трекері: датчики на різній землі зводяться в одну систему висот, а показується висота НАД ЗЕМЛЕЮ під ціллю.

Висоти в трекері відлічуються від землі в точці (0, 0); без файлу рельєфу земля пласка (стара поведінка)."""
import logging
import math

import numpy as np
import pytest

from dronewatch.fusion.models import Sensor
from dronewatch.service import config, evaluate
from dronewatch.service.app import build_runtime
from dronewatch.service.engine import Engine, Zone
from dronewatch.service.terrain import GroundFrame
from test_identification import Clock, bearing
from test_occlusion import ORIGIN, make_terrain


def slope(x, y):
    """Земля росте на захід: 200 м на x=-500, 100 м у (0, 0), 40 м на x=300."""
    return 100 - 0.2 * x


def radar_at(x, y, mast=2.0):
    return Sensor("radar1", "radar", (x, y, mast), (5.0, 0.012, 0.026), 0.9, 1500, 0.0, "radar")


def make_engine(clock, sensors, terrain):
    return Engine(sensors, [Zone("z", 1000, "WARNING")], clock=clock, min_age_s=0.0, require_radar=False,
                  origin=ORIGIN, terrain=terrain)


def radar_event(clock, radar_xy, radar_abs, x, y, target_abs):
    """Те, що справді міряє радар: від своєї абсолютної висоти до абсолютної висоти цілі."""
    dx, dy, dz = x - radar_xy[0], y - radar_xy[1], target_abs - radar_abs
    return {"sensor_id": "radar1", "ts": clock.now, "range_m": math.hypot(dx, dy, dz),
            "azimuth_deg": bearing(radar_xy, (x, y)), "elevation_deg": math.degrees(math.atan2(dz, math.hypot(dx, dy)))}


def fly(eng, clock, path, ground=slope, radar_xy=(-500.0, 0.0), mast=2.0):
    """path: список (x, y, висота над рівнем моря), по точці на скан."""
    radar_abs = float(ground(radar_xy[0], radar_xy[1])) + mast
    for x, y, alt in path:
        eng.ingest([radar_event(clock, radar_xy, radar_abs, x, y, alt)])
        eng.tick()
        clock.now += 0.5


def test_altitude_is_reported_above_the_ground_under_the_target_not_above_the_radar_ground():
    clock = Clock()
    eng = make_engine(clock, [radar_at(-500, 0)], make_terrain(slope))
    fly(eng, clock, [(300.0, 0.0, 120.0)] * 14)       # земля під ціллю 40 м, отже 80 м над нею
    t = eng.state()["tracks"][0]
    assert t["alt_known"] is True
    assert t["z"] == pytest.approx(80, abs=5)
    assert eng.alerts[0]["pos"][2] == pytest.approx(80, abs=5)


def test_level_flight_towards_rising_ground_loses_height_above_ground_without_diving():
    clock = Clock()
    eng = make_engine(clock, [radar_at(-500, 0)], make_terrain(slope))
    fly(eng, clock, [(400 - 15 * i * 0.5, 0.0, 200.0) for i in range(40)])   # рівно на 200 м над морем, на захід
    t = eng.state()["tracks"][0]
    x = 400 - 15 * 39 * 0.5
    assert t["z"] == pytest.approx(200 - slope(x, 0), abs=10)
    assert t["diving"] is False


def test_time_to_ground_ends_on_the_slope_not_on_a_flat_plane():
    frame = GroundFrame(make_terrain(slope))
    # у системі трекера (від землі в (0, 0)): ціль на x=200, на 40 м вище нуля, отже 80 м над землею
    x = np.array([200.0, 0.0, 40.0, -20.0, 0.0, -4.0])
    # зустріч: 40 - 4τ = -0.2 * (200 - 20τ)  ->  τ = 10; пласка модель дала б 80 / 4 = 20 с
    assert frame.impact_time(x) == pytest.approx(10, abs=0.3)


def test_time_to_ground_is_unknown_when_the_path_leaves_the_terrain_file():
    frame = GroundFrame(make_terrain(slope))
    assert frame.impact_time(np.array([0.0, 0.0, 500.0, 1000.0, 0.0, -1.0])) is None


def test_target_outside_the_terrain_file_has_unknown_altitude():
    clock = Clock()
    terrain = make_terrain(slope, tiles=1)
    frame = GroundFrame(terrain)
    east = next(x for x in range(0, 3000, 25) if math.isnan(frame.height(x + 100.0, 0.0))) + 150.0
    west = next(-x for x in range(0, 3000, 25) if math.isnan(frame.height(-x - 100.0, 0.0)))
    radar_x = float(west + 50 if west < -150 else 0.0)
    eng = make_engine(clock, [radar_at(radar_x, 0)], terrain)
    fly(eng, clock, [(east, 0.0, 150.0)] * 14, radar_xy=(radar_x, 0.0))
    t = eng.state()["tracks"][0]
    assert t["alt_known"] is False and t["ttg"] is None


def test_bearing_only_track_starts_at_the_assumed_height_above_local_ground():
    hill = make_terrain(lambda x, y: 100 + 0.5 * np.clip(x, 0, None))
    rf = Sensor("rf1", "bearing", (400, -300, 0), (0.09,), 0.7, 1800, 0.0, "rf")
    ac = Sensor("ac1", "bearing", (-300, 200, 0), (0.17,), 0.6, 700, 0.0, "acoustic")
    clock = Clock()
    eng = make_engine(clock, [rf, ac], hill)
    for _ in range(16):
        eng.ingest([{"sensor_id": "rf1", "ts": clock.now, "azimuth_deg": bearing((400, -300), (200, 150))},
                    {"sensor_id": "ac1", "ts": clock.now, "azimuth_deg": bearing((-300, 200), (200, 150))}])
        eng.tick()
        clock.now += 0.5
    tr = eng.tracker.confirmed()[0]
    assert tr.x[2] == pytest.approx(100 + 60, abs=3)   # земля там на 100 м вище, ніж у (0, 0)


def test_sensor_height_in_config_stays_above_ground_and_sensors_are_not_mutated():
    sensor = radar_at(-500, 0)
    eng = make_engine(Clock(), [sensor], make_terrain(slope))
    assert eng.config()["sensors"][0]["height"] == 2.0
    assert sensor.pos[2] == 2.0 and eng.sensors["radar1"].pos[2] == 2.0
    assert eng.tracker.sensors["radar1"].pos[2] == pytest.approx(102, abs=1)
    eng.reset()
    assert eng.tracker.sensors["radar1"].pos[2] == pytest.approx(102, abs=1)   # не піднімається двічі
    eng.set_sensors([radar_at(300, 0)])
    assert eng.tracker.sensors["radar1"].pos[2] == pytest.approx(-58, abs=1)
    assert eng.config()["terrain"] is True


def test_sensor_outside_the_terrain_file_turns_terrain_off_loudly(caplog):
    with caplog.at_level(logging.ERROR, logger="dronewatch.engine"):
        eng = make_engine(Clock(), [radar_at(-500, 0), Sensor("rf1", "bearing", (30_000, 0, 0), (0.09,), 0.7, 1800, 0.0, "rf")],
                          make_terrain(slope))
    assert eng.config()["terrain"] is False
    assert eng.tracker.sensors["radar1"].pos[2] == 2.0
    assert "рельєф" in caplog.text and "rf1" in caplog.text


def test_live_service_gives_terrain_to_the_tracker_but_demo_does_not(tmp_path):
    t = make_terrain(slope)
    dem = tmp_path / "dem.npz"
    np.savez(dem, elev=t.elev, zoom=np.array([t.zoom]), tile0=np.array(t.tile0))
    m = config.MapCfg(buildings=str(tmp_path / "none.npz"), dem=str(dem))
    live = config.Config(mode="live", origin=config.OriginCfg(lat=ORIGIN[0], lon=ORIGIN[1]), map=m,
                         auth=config.AuthCfg(mode="disabled"),
                         sensors=[config.SensorCfg(id="radar1", type="radar", position=[-500, 0, 2], max_range=1500)],
                         zones=[config.ZoneCfg(name="z", radius_m=600, level="WARNING")],
                         dashboard=config.DashboardCfg(auth="disabled"))
    runtime = build_runtime(live)
    assert runtime.engine.config()["terrain"] is True
    offline = evaluate.engine_for(config.build_sensors(live), Clock(), scan_dt=live.scan_dt, cfg=live)
    assert offline.tracker.sensors["radar1"].pos[2] == pytest.approx(runtime.engine.tracker.sensors["radar1"].pos[2])
    assert offline.config()["terrain"] is True
    offline.close()
    runtime.engine.close()
    dem.write_bytes(b"bad")
    report = evaluate.evaluate_files([{"sensor_id": "radar1", "ts": 1.0, "heartbeat": True}], None,
                                     sensors=config.build_sensors(live), cfg=live)
    assert not report["terrain"] and report["terrain_error"]
    assert "рельєф не враховано" in evaluate.format_report(report)
    demo = config.Config(mode="demo", origin=config.OriginCfg(lat=ORIGIN[0], lon=ORIGIN[1]), map=m)
    assert build_runtime(demo).engine.config()["terrain"] is False   # симулятор живе на пласкій землі


def test_state_tells_the_operator_why_terrain_is_off():
    far = Sensor("rf1", "bearing", (30_000, 0, 0), (0.09,), 0.7, 1800, 0.0, "rf")
    eng = make_engine(Clock(), [radar_at(-500, 0), far], make_terrain(slope))
    assert "rf1" in eng.state()["terrain_error"]
    eng.set_sensors([radar_at(-500, 0)])   # розстановку виправили: попередження зникає
    assert eng.state()["terrain_error"] is None


def test_no_terrain_file_is_not_an_error():
    assert make_engine(Clock(), [radar_at(-500, 0)], None).state()["terrain_error"] is None


def test_corrupt_terrain_file_is_reported_in_live_mode_only(tmp_path):
    dem = tmp_path / "dem.npz"
    dem.write_bytes(b"not a terrain file")
    m = config.MapCfg(buildings=str(tmp_path / "none.npz"), dem=str(dem))
    live = config.Config(mode="live", origin=config.OriginCfg(lat=ORIGIN[0], lon=ORIGIN[1]), map=m,
                         auth=config.AuthCfg(mode="disabled"),
                         sensors=[config.SensorCfg(id="radar1", type="radar", position=[-500, 0, 2], max_range=1500)],
                         zones=[config.ZoneCfg(name="z", radius_m=600, level="WARNING")],
                         dashboard=config.DashboardCfg(auth="disabled"))
    error = build_runtime(live).engine.state()["terrain_error"]
    assert error and str(tmp_path) not in error   # шлях на сервері глядачам дашборда не віддаємо
    assert build_runtime(config.Config(mode="demo", map=m)).engine.state()["terrain_error"] is None
