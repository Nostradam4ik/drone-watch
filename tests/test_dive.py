"""Пікірування (кінцева фаза атаки) і типи дронів у вбудованому demo-режимі."""
import math
import random
import time

import numpy as np
import pytest

from dronewatch.service.catalog import DRONES
from dronewatch.service.demo import DemoSource, make_sensors
from dronewatch.service.engine import Zone
from dronewatch.service.forecast import forecast, turn_offset, turn_rate
from dronewatch.service.terrain import time_to_ground
from dronewatch.service.watch import IMPACT_FLOOR_M, impact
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
    imp = impact(x, np.diag([4.0, 4.0, 4.0, 1.0, 1.0, 1.0]), 2.0, eng.zones)
    assert (imp["zone"], imp["near_edge"]) == (zone, near_edge), imp


def test_impact_circle_does_not_shrink_to_nothing_just_above_the_ground():
    """За пів секунди до землі похибка самого фільтра мізерна, а справжні промахи ні: коло має мінімальний запас."""
    eng = make_engine(Clock())
    x = np.array([300.0, 0.0, 10.0, 0.0, 0.0, -20.0])
    tight = np.diag([0.5, 0.5, 0.5, 0.1, 0.1, 0.1])
    assert impact(x, tight, 0.5, eng.zones)["r"] == pytest.approx(IMPACT_FLOOR_M, abs=0.5)
    wide = forecast(x, tight * 400, horizons=(8.0,))[0]["r"]   # далеко від землі: запас додається квадратично й майже непомітний
    assert impact(x, tight * 400, 8.0, eng.zones)["r"] == pytest.approx(math.hypot(wide, IMPACT_FLOOR_M), abs=0.1)


# ---------- поворот: точка лишається, коло ширшає ----------
def circle_hist(omega_deg, heading_deg=0.0, speed=20.0, n=13, dt=0.5):
    """Історія швидкості (час, vx, vy) цілі, що крутить зі сталою кутовою швидкістю."""
    out = []
    for i in range(n):
        a = math.radians(heading_deg + omega_deg * i * dt)
        out.append((i * dt, speed * math.cos(a), speed * math.sin(a)))
    return out


@pytest.mark.parametrize(("omega", "heading"), [(10.0, 0.0), (-8.0, 30.0), (12.0, 170.0)])   # 170: курс переходить через 180
def test_turn_rate_of_a_steady_turn(omega, heading):
    assert turn_rate(circle_hist(omega, heading)) == pytest.approx(math.radians(omega))


def test_turn_rate_is_zero_when_there_is_no_clear_turn():
    assert turn_rate(circle_hist(0.0)) == 0.0
    assert turn_rate(circle_hist(10.0, n=3)) == 0.0            # замало точок
    rng = random.Random(1)
    noisy = [(i * 0.5, 20.0 + rng.gauss(0, 1), rng.gauss(0, 3)) for i in range(13)]
    assert turn_rate(noisy) == 0.0                              # тремтіння швидкості, а не поворот


def test_turn_rate_looks_only_at_the_last_seconds_and_is_capped():
    old = circle_hist(10.0)                                     # 0..6 с крутив
    h = old[-1]
    after = [(h[0] + i * 0.5, h[1], h[2]) for i in range(1, 15)]   # далі 7 с прямо
    assert turn_rate(old + after) == 0.0
    assert turn_rate(circle_hist(60.0, n=8)) == pytest.approx(math.radians(30.0))


def test_turn_offset_is_the_gap_between_the_arc_and_the_straight_line():
    omega, ttg = math.pi / 8, 4.0                               # чверть кола за 4 с
    radius = 10.0 / omega
    expected = math.dist((radius, radius), (10.0 * ttg, 0.0))
    assert turn_offset(10.0, 0.0, omega, ttg, lead=0.0) == pytest.approx(expected)
    assert turn_offset(10.0, 0.0, 0.0, ttg) == 0.0
    assert turn_offset(10.0, 0.0, omega, ttg) > expected        # фільтр відстає: курс уперед ще на секунду


def test_a_turning_dive_gets_a_wider_circle_around_the_same_point():
    eng = make_engine(Clock())
    hist = circle_hist(10.0)
    x = np.array([300.0, 0.0, 80.0, hist[-1][1], hist[-1][2], -16.0])
    P = np.diag([4.0, 4.0, 4.0, 1.0, 1.0, 1.0])
    plain, turning = impact(x, P, 5.0, eng.zones), impact(x, P, 5.0, eng.zones, hist)
    assert (turning["x"], turning["y"]) == (plain["x"], plain["y"])
    bend = turn_offset(float(x[3]), float(x[4]), turn_rate(hist), 5.0)
    assert bend > 5.0
    assert turning["r"] == pytest.approx(math.hypot(plain["r"], bend), abs=0.1)
    assert impact(x, P, 5.0, eng.zones, circle_hist(0.0)) == plain


def turning_dive():
    """Піке з поворотом 8°/с: повертає стан після останнього скану й рушій."""
    clock = Clock()
    eng = make_engine(clock)
    rng = random.Random(4)
    x, y, speed = -300.0, 500.0, 20.0
    for i in range(34):
        heading = math.radians(8.0 * max(0.0, i * 0.5 - 6.0))
        x, y = x + speed * 0.5 * math.cos(heading), y + speed * 0.5 * math.sin(heading)
        pos = (x, y, max(250.0 - 8.0 * i * 0.5, 1.0))
        eng.ingest([
            {"sensor_id": "radar1", "ts": clock.now, "range_m": math.hypot(*pos) + rng.gauss(0, 3),
             "azimuth_deg": bearing((0, 0), pos) + rng.gauss(0, 0.4), "elevation_deg": math.degrees(math.atan2(pos[2], math.hypot(x, y)))},
            {"sensor_id": "rf1", "ts": clock.now, "azimuth_deg": bearing((400, -300), pos) + rng.gauss(0, 1.0)},
        ])
        eng.tick()
        clock.now += 0.5
    return eng


def test_the_dashboard_circle_of_a_turning_dive_is_widened_by_the_track_history():
    eng = turning_dive()
    tracks = eng.state()["tracks"]
    assert len(tracks) == 1 and tracks[0]["impact"] is not None
    tr = eng.tracker.tracks[0]
    plain = impact(tr.x, tr.P, time_to_ground(eng.ground, tr.x), eng.zones)
    assert tracks[0]["impact"]["r"] > plain["r"] + 3.0


def test_velocity_history_is_dropped_with_the_track_and_on_reset():
    eng = turning_dive()
    assert list(eng.watch.v_hist) == [eng.tracker.tracks[0].id]
    assert eng.watch.v_hist[eng.tracker.tracks[0].id][0][0] >= eng.watch.v_hist[eng.tracker.tracks[0].id][-1][0] - 6.0 - 1e-6
    eng.reset()
    assert eng.watch.v_hist == {}
    eng = turning_dive()
    eng.tracker.tracks.clear()
    eng.tick()
    assert eng.watch.v_hist == {}
