"""Старт треку з радара: заявлена фільтром похибка має відповідати справжньому розкиду замірів цього радара."""
import numpy as np
import pytest

from dronewatch.fusion.sim import make_sensor
from dronewatch.fusion.tracker import Tracker


def first_track(type_id, pos):
    radar = make_sensor(type_id, "radar1", 0, 0)
    z = radar.h(np.concatenate([pos, np.zeros(3)]))
    tracker = Tracker([radar])
    tracker.step(10.0, [("radar1", z)])
    assert len(tracker.tracks) == 1
    return radar, z, tracker.tracks[0]


def real_scatter(radar, pos):
    """Еталон без формул трекера: беремо тисячі зашумлених замірів тієї самої точки й дивимось, куди вони лягають."""
    z = radar.h(np.concatenate([pos, np.zeros(3)]))
    r, az, el = (z + np.random.default_rng(1).normal(0, radar.sigma, (200_000, 3))).T
    points = radar.pos + np.stack([r * np.cos(el) * np.cos(az), r * np.cos(el) * np.sin(az), r * np.sin(el)], axis=1)
    return np.cov(points.T)


@pytest.mark.parametrize(("type_id", "pos"), [
    ("radar-long", (2600.0, 900.0, 120.0)),     # далеко: кутова похибка дає десятки метрів убік і понад сотню у висоту
    ("radar-long", (-300.0, -2700.0, 150.0)),
    ("radar-mid", (900.0, 1100.0, 90.0)),
    ("radar-short", (60.0, -120.0, 40.0)),      # близько й точний радар: похибка лише кілька метрів
])
def test_new_track_position_uncertainty_matches_the_radar_scatter(type_id, pos):
    radar, _, track = first_track(type_id, np.array(pos))
    expected = real_scatter(radar, np.array(pos))
    # 5 %: якобіан це лінійне наближення; на 2,7 км із похибкою кута 2,5° кривина дуги додає ще ~3 % уздовж променя
    assert np.sqrt(np.diag(track.P[:3, :3])) == pytest.approx(np.sqrt(np.diag(expected)), rel=0.05)
    def correlation(cov):
        return cov / np.sqrt(np.outer(np.diag(cov), np.diag(cov)))
    assert correlation(track.P[:3, :3]) == pytest.approx(correlation(expected), abs=0.03)   # еліпс ще й повернутий правильно
    for _, cov in track.models:   # обидві моделі IMM стартують з тієї самої похибки
        assert cov == pytest.approx(track.P)


def test_the_first_radar_hit_still_counts_for_confirmation_and_sensor_kinds():
    radar, z, track = first_track("radar-mid", np.array([400.0, 300.0, 60.0]))
    assert list(track.hist) == [2]
    assert list(track.radar_scans) == [1]
    assert track.kinds["radar"] == 10.0
    assert track.misses == 0 and track.radar_miss == 0
    assert radar.h(track.x) == pytest.approx(z)   # позиція рівно там, куди показав радар
