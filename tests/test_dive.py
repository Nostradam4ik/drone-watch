"""Пікірування (кінцева фаза атаки) і типи дронів у вбудованому demo-режимі."""
import math
import random
import time

import numpy as np
import pytest

from dronewatch.service.catalog import DRONES
from dronewatch.service.demo import DemoSource, make_sensors
from dronewatch.service.engine import IMPACT_FLOOR_M, Zone
from dronewatch.service.forecast import forecast
from test_identification import Clock, bearing, make_engine


def fly(vz, steps=16, v=(15.0, 0.0), z0=120.0):
    clock = Clock()
    eng = make_engine(clock)
    rng = random.Random(4)
    for i in range(steps):
        t = i * 0.5
        pos = (-300 + v[0] * t, 500 + v[1] * t, max(z0 + vz * t, 1.0))
        r = (pos[0] ** 2 + pos[1] ** 2 + pos[2] ** 2) ** 0.5
        eng.ingest([
            {"sensor_id": "radar1", "ts": clock.now, "range_m": r + rng.gauss(0, 3), "azimuth_deg": bearing((0, 0), pos) + rng.gauss(0, 0.4),
             "elevation_deg": math.degrees(math.atan2(pos[2], math.hypot(pos[0], pos[1])))},
            {"sensor_id": "rf1", "ts": clock.now, "azimuth_deg": bearing((400, -300), pos) + rng.gauss(0, 1.0)},
        ])
        eng.tick()
        clock.now += 0.5
    return eng.state()["tracks"]


def test_steep_descent_is_reported_as_diving_with_time_to_ground():
    tracks = fly(vz=-8.0, steps=34, z0=250.0)
    assert len(tracks) == 1
    t = tracks[0]
    assert t["diving"] is True and t["vz"] < -3.0
    assert t["ttg"] is not None and 0 < t["ttg"] < 60


def test_level_flight_is_not_diving():
    t = fly(vz=0.0, steps=34, z0=250.0)[0]
    assert t["diving"] is False and t["ttg"] is None


def test_gentle_descent_is_not_diving():
    """Повільне зниження (глісада, ~1 м/с) не пікірування: шум висоти не має лякати оператора."""
    t = fly(vz=-1.0, steps=34, z0=250.0)[0]
    assert t["diving"] is False


def test_demo_rf_detections_carry_a_model_and_radar_never_does():
    src = DemoSource(make_sensors())
    src.started = time.time() - 60   # ніби демо йде вже хвилину: poll віддасть усі події цих 60 с
    events, _truth, _ = src.poll()
    by_sensor = {}
    for e in events:
        by_sensor.setdefault(e["sensor_id"], []).append(e)
    rf_models = {e["drone_model"] for e in by_sensor["rf1"] if "drone_model" in e}
    assert rf_models and rf_models <= set(DRONES)
    assert not any("drone_model" in e for e in by_sensor["radar1"] + by_sensor["ac1"])


def test_demo_swarm_has_a_target_that_dives_to_the_ground():
    src = DemoSource(make_sensors())
    s0 = next(t for t in src.targets if t.name == "S0")
    assert s0.wp[-1][3] == 0.0 and s0.wp[-2][3] > 30   # пікірує до землі з висоти
    assert all(t.wp[-1][3] > 0 for t in src.targets if t.name != "S0")


def test_a_brand_new_track_is_never_called_diving():
    """У щойно створеного треку оцінка вертикальної швидкості ще не зійшлась: пікірування не оголошуємо, хоч би що вона показувала."""
    for t in fly(vz=-8.0, steps=8):
        assert t["diving"] is False


# ---------- куди впаде: точка, зона й чесність щодо неточності ----------
def test_diving_target_reports_where_it_will_hit_and_in_which_zone():
    t = fly(vz=-8.0, steps=34, z0=250.0)[0]
    imp = t["impact"]
    assert imp["x"] == pytest.approx(t["x"] + t["vx"] * t["ttg"], abs=3.0)   # t["vx"] і ttg у кадрі округлені
    assert imp["y"] == pytest.approx(t["y"] + t["vy"] * t["ttg"], abs=3.0)
    assert imp["zone"] == ("z" if math.hypot(imp["x"], imp["y"]) <= 600 else None)
    assert imp["r"] > 0


@pytest.mark.parametrize("vz", [0.0, -1.0])
def test_target_that_is_not_diving_has_no_impact_prediction(vz):
    assert fly(vz=vz, steps=34, z0=250.0)[0]["impact"] is None


@pytest.mark.parametrize(("east", "zone", "near_edge"), [
    (0.0, "inner", False),     # посеред внутрішньої зони
    (195.0, "inner", True),    # за 5 м від її межі: зона непевна
    (205.0, "outer", True),    # щойно за межею
    (400.0, "outer", False),
    (900.0, None, False),      # далеко поза зонами
])
def test_impact_zone_is_marked_uncertain_near_a_zone_boundary(east, zone, near_edge):
    eng = make_engine(Clock())
    eng.zones = [Zone("outer", 600, "WARNING"), Zone("inner", 200, "CRITICAL")]
    x = np.array([east, 0.0, 40.0, 0.0, 0.0, -20.0])   # прямовисно вниз, 2 с до землі: точка під ціллю
    imp = eng._impact(x, np.diag([4.0, 4.0, 4.0, 1.0, 1.0, 1.0]), 2.0)
    assert (imp["zone"], imp["near_edge"]) == (zone, near_edge), imp


def test_impact_circle_does_not_shrink_to_nothing_just_above_the_ground():
    """За пів секунди до землі похибка самого фільтра мізерна, а справжні промахи ні: коло має мінімальний запас."""
    eng = make_engine(Clock())
    x = np.array([300.0, 0.0, 10.0, 0.0, 0.0, -20.0])
    tight = np.diag([0.5, 0.5, 0.5, 0.1, 0.1, 0.1])
    assert eng._impact(x, tight, 0.5)["r"] == pytest.approx(IMPACT_FLOOR_M, abs=0.5)
    wide = forecast(x, tight * 400, horizons=(8.0,))[0]["r"]   # далеко від землі: запас додається квадратично й майже непомітний
    assert eng._impact(x, tight * 400, 8.0)["r"] == pytest.approx(math.hypot(wide, IMPACT_FLOOR_M), abs=0.1)
