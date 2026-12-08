"""Карта точності: теоретична межа похибки позиції (інформація Фішера) з геометрії датчиків."""
import math

import numpy as np
import pytest

from dronewatch.fusion.sim import make_sensor
from dronewatch.service.accuracy import position_sigma
from dronewatch.service.coverage import coverage


def one(sensors, x, y, z=30.0):
    h, v = position_sigma(sensors, [np.ones(1, bool)] * len(sensors), np.array([x]), np.array([y]), z)
    return float(h[0]), float(v[0])


def test_single_radar_matches_the_hand_calculation():
    """Радар на 300 м по осі x: по дальності σ_r = 5 м, поперек σ = r·σ_az = 300·0.7° ≈ 3.7 м, тож горизонтально ≈ sqrt(25 + 13.4)."""
    r = make_sensor("radar-mid", "r1", 0, 0)
    h, _ = one([r], 300.0, 0.0, 0.0)
    expected = math.sqrt(5.0 ** 2 + (300 * math.radians(0.7)) ** 2)
    assert h == pytest.approx(expected, rel=0.03)


def test_error_grows_with_distance_from_a_radar():
    r = make_sensor("radar-mid", "r1", 0, 0)
    assert one([r], 200, 0)[0] < one([r], 800, 0)[0]


def test_a_second_radar_never_makes_it_worse():
    a, b = make_sensor("radar-mid", "r1", 0, 0), make_sensor("radar-mid", "r2", 400, 300)
    assert one([a, b], 150, 100)[0] < one([a], 150, 100)[0]


def test_one_bearing_sensor_alone_gives_no_fix():
    """Пеленг без другого напрямку не дає відстані: похибка впирається у слабку апріорну (сотні метрів)."""
    h, _ = one([make_sensor("rf", "rf1", 0, 0)], 400, 0)
    assert h > 200


def test_two_bearings_at_a_right_angle_beat_two_that_line_up():
    wide = one([make_sensor("rf", "a", 0, 0), make_sensor("acoustic", "b", 400, 400)], 400, 0)[0]
    narrow = one([make_sensor("rf", "a", 0, 0), make_sensor("acoustic", "b", -100, 0)], 400, 0)[0]
    assert wide < narrow


def test_sensor_that_does_not_see_the_point_adds_nothing():
    r1, r2 = make_sensor("radar-mid", "r1", 0, 0), make_sensor("radar-mid", "r2", 400, 300)
    h2, _ = position_sigma([r1, r2], [np.ones(1, bool), np.zeros(1, bool)], np.array([150.0]), np.array([100.0]), 30.0)
    assert float(h2[0]) == pytest.approx(one([r1], 150, 100)[0], rel=1e-6)


def test_no_sensor_means_no_value():
    h, v = position_sigma([make_sensor("radar-mid", "r1", 0, 0)], [np.zeros(1, bool)], np.array([5.0]), np.array([5.0]), 30.0)
    assert np.isnan(h[0]) and np.isnan(v[0])


def test_coverage_reports_accuracy_only_on_request():
    sensors = [make_sensor("radar-mid", "r1", 0, 0)]
    assert "accuracy" not in coverage(sensors)
    acc = coverage(sensors, accuracy=True)["accuracy"]
    cells = coverage(sensors)["cells"]
    assert len(acc["h"]) == len(cells) and len(acc["v"]) == len(cells)
    assert abs(sum(acc["stats"]) - 100.0) < 0.5 and acc["bins_m"] == [5, 10, 25, 50, 100]
    assert acc["median_h_m"] is not None and acc["median_h_m"] > 0
