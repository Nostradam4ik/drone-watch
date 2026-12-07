"""Звук іде повільно: акустичний датчик чує дрона там, де той був r/343 с тому. Модель датчика, симулятор, емулятор, трекер."""
import math

import numpy as np
import pytest

from dronewatch.emulator import emulate
from dronewatch.fusion.models import SOUND_SPEED, Sensor
from dronewatch.fusion.sim import Target, emission_time, make_sensor, simulate
from dronewatch.fusion.tracker import Tracker


def acoustic(pos=(0.0, 0.0, 0.0), pd=1.0, sigma_deg=3.0) -> Sensor:
    return Sensor("ac", "bearing", pos, (math.radians(sigma_deg),), pd, 900, 0.0, "acoustic")


def test_only_acoustic_sensors_have_propagation_delay():
    assert acoustic().prop_speed == acoustic().prop_comp == SOUND_SPEED
    for kind in ("radar-mid", "rf"):
        s = make_sensor(kind, "s", 0, 0)
        assert s.prop_speed == 0 and s.prop_comp == 0
    assert make_sensor("acoustic", "a", 0, 0).prop_comp == SOUND_SPEED


def test_emission_time_solves_distance_over_speed_of_sound():
    tg = Target("A", [(0, 700, 0, 0), (10, 700, 0, 0)])
    assert emission_time(tg, acoustic(), 5.0) == pytest.approx(5.0 - 700 / SOUND_SPEED)
    moving = Target("B", [(0, -500, 300, 50), (60, 500, 300, 50)])
    t = emission_time(moving, acoustic(), 40.0)
    assert 40.0 - t == pytest.approx(np.linalg.norm(moving.pos(t)) / SOUND_SPEED, abs=1e-9)


def test_model_predicts_exactly_where_the_sound_came_from():
    """Ціль летить рівно: прогноз із поточного стану має збігтися з тим, що чути (висота 0: горизонтальна відстань = повна)."""
    s = acoustic()
    tg = Target("A", [(0, -900, 400, 0), (60, 900, 400, 0)])
    v = np.array([30.0, 0.0, 0.0])
    for t in (5.0, 25.0, 45.0):
        heard = s.h(np.concatenate([tg.pos(emission_time(tg, s, t)), np.zeros(3)]))
        x = np.concatenate([tg.pos(t), v])
        assert np.degrees(s.residual(heard, s.h(x)))[0] == pytest.approx(0.0, abs=1e-6)
        s.prop_comp = 0.0
        assert abs(np.degrees(s.residual(heard, s.h(x)))[0]) > 2.0   # без компенсації пеленг відстає на градуси
        s.prop_comp = SOUND_SPEED


def test_travel_time_ignores_altitude():
    s = acoustic()
    low, high = np.array([300.0, 0, 10, 20, 5, 0]), np.array([300.0, 0, 200, 20, 5, -30])
    assert s.h(low) == pytest.approx(s.h(high))
    H = s.jacobian(low)
    assert np.all(H[:, [2, 5]] == 0)   # пеленг нічого не знає про висоту, тож і вчити її з нього не можна


@pytest.mark.parametrize("age", [0.0, 0.3])
def test_jacobian_matches_numeric_with_sound_delay(age):
    s = acoustic(pos=(-300.0, 200.0, 0.0))
    s.latency_comp = 0.2
    rng = np.random.default_rng(3)
    for _ in range(50):
        x = np.concatenate([rng.uniform(-600, 600, 2), [rng.uniform(10, 150)], rng.uniform(-50, 50, 2), [rng.uniform(-5, 5)]])
        numeric = np.zeros((1, 6))
        for i in range(6):
            d = np.zeros(6)
            d[i] = 1e-4
            numeric[:, i] = s.residual(s.h(x + d, age), s.h(x - d, age)) / 2e-4
        assert s.jacobian(x, age) == pytest.approx(numeric, abs=1e-7)


def test_h_ages_matches_h_for_each_age():
    s = acoustic()
    x = np.array([400.0, -150, 70, -25, 10, 1])
    ages = np.array([0.0, 0.1, 0.45])
    assert s.h_ages(x, ages) == pytest.approx(np.array([s.h(x, a) for a in ages]))


def test_simulator_delays_the_bearing_of_a_moving_target():
    s = acoustic()
    s.sigma = np.zeros(1)
    tg = Target("A", [(0, -450, 300, 0), (30, 450, 300, 0)])   # 30 м/с
    for t, dets, truth in simulate([s], [tg], duration=30.0, seed=1):
        if not dets or "A" not in truth:
            continue
        now = math.atan2(truth["A"][1], truth["A"][0])
        heard = tg.pos(emission_time(tg, s, float(t)))
        assert dets[0][1][0] == pytest.approx(math.atan2(heard[1], heard[0]), abs=1e-9)
        if 10 < t < 20:
            assert abs(math.degrees(dets[0][1][0] - now)) > 3   # дрон уже далеко від того місця, звідки чути
    assert not simulate([s], [Target("B", [(0, 600, 0, 0), (1, 600, 0, 0)])], duration=1.0)[0][1]   # звук іще не долетів


def test_emulator_delays_only_the_microphone():
    tg = emulate.Target("A", [(0, 686, 0, 0), (100, 686, 0, 0)])
    mic = {"id": "ac1", "kind": "bearing", "label": "acoustic", "pos": [0, 0], "max_range": 900}
    rf = {**mic, "id": "rf1", "label": "rf"}
    assert emulate.heard_at(mic, tg, 10.0) == pytest.approx(10.0 - 2.0)
    assert emulate.heard_at(rf, tg, 10.0) == 10.0
    assert emulate.SOUND_SPEED == SOUND_SPEED


def _along_track_bias(comp: bool, speed: float) -> tuple[float, float]:
    """Чотири мікрофони без радара: середня похибка вздовж курсу й медіана висоти треку."""
    along: list[float] = []
    alt: list[float] = []
    for seed in range(1, 6):
        sensors = [Sensor(f"a{i}", "bearing", p, (math.radians(3),), 0.9, 900, 0.05, "acoustic")
                   for i, p in enumerate([(-350, -250, 0), (350, -250, 0), (350, 250, 0), (-350, 250, 0)])]
        if not comp:
            for s in sensors:
                s.prop_comp = 0.0
        tracker = Tracker(sensors)
        end = 900 / speed
        for t, dets, truth in simulate(sensors, [Target("A", [(0, -450, 40, 60), (end, 450, 40, 60)])], duration=end, seed=seed):
            tracker.step(t, dets)
            for tr in tracker.confirmed():
                if "A" in truth and np.linalg.norm(tr.x[:2] - truth["A"][:2]) < 150:
                    along.append(float(tr.x[0] - truth["A"][0]))
                    alt.append(float(tr.x[2]))
    return float(np.mean(along)), float(np.median(alt))


@pytest.mark.parametrize("speed", [15.0, 30.0])
def test_tracker_removes_the_lag_and_does_not_drift_in_altitude(speed):
    lagging, _ = _along_track_bias(False, speed)
    fixed, altitude = _along_track_bias(True, speed)
    assert lagging < -0.6 * speed   # відставання ≈ швидкість × (відстань / 343)
    assert abs(fixed) < 5
    assert 0 < altitude < 150   # раніше спроба врахувати висоту в τ заганяла трек на кілометри під землю
