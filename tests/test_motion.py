"""Рух цілей, близький до справжнього: крейсерські швидкості моделей, поворот із креном, гальмування й зависання, пориви."""
import numpy as np
import pytest

from dronewatch.fusion.motion import FLIGHT, G, flight_path, maneuver_targets
from dronewatch.fusion.sim import SWARM_MODELS, swarm_targets
from dronewatch.service.evaluate import evaluate_files, simulate_recording, truth_set

START, VIA = np.array([-800.0, 0.0, 70.0]), np.array([0.0, 0.0, 70.0])


def kinematics(wp: np.ndarray):
    """(швидкість, повне горизонтальне прискорення, швидкість повороту) по вершинах шляху."""
    dt = np.diff(wp[:, 0])[:, None]
    v = np.diff(wp[:, 1:3], axis=0) / dt
    speed = np.linalg.norm(v, axis=1)
    mid = (dt[1:, 0] + dt[:-1, 0]) / 2
    accel = np.linalg.norm(np.diff(v, axis=0), axis=1) / mid
    heading = np.unwrap(np.arctan2(v[:, 1], v[:, 0]))
    return speed, accel, np.abs(np.diff(heading)) / mid


def test_every_swarm_model_has_a_flight_profile_with_honest_origin():
    for key in SWARM_MODELS:
        p = FLIGHT[key]
        assert 5 < p["cruise_ms"] <= 60 and 10 <= p["bank_deg"] <= 45
        assert p["source"].startswith("http") or "припущення" in p["source"]
    assert FLIGHT["geran-2"]["cruise_ms"] == pytest.approx(50, abs=2)   # 180-185 км/год
    assert FLIGHT["anafi-usa"]["hover"] and not FLIGHT["geran-2"]["hover"]


@pytest.mark.parametrize("speed", [18.0, 50.0])
def test_smooth_turn_keeps_speed_and_respects_the_bank_limit(speed):
    wp = flight_path(START, VIA, turn_deg=90.0, speed=speed, bank_deg=30.0, leg_out=800.0)
    v, accel, rate = kinematics(wp)
    limit = G * np.tan(np.radians(30.0))
    assert v == pytest.approx(speed, rel=0.01)
    assert accel.max() < 1.05 * limit
    assert rate.max() == pytest.approx(limit / speed, rel=0.05)   # коло радіуса v² / (g tg крен)
    end = wp[-1, 1:3]
    assert end[1] > 700   # повернув ліворуч на 90°: друге плече йде на північ
    assert wp[:, 3] == pytest.approx(70.0)


def test_instant_turn_is_the_old_sharp_corner():
    wp = flight_path(START, VIA, turn_deg=90.0, speed=18.0, bank_deg=30.0, leg_out=400.0, smooth=False)
    _, accel, _ = kinematics(wp)
    assert accel.max() > 50
    assert np.linalg.norm(wp[:, 1:3] - VIA[:2], axis=1).min() < 1.0   # проходить точно через вершину


def test_hover_brakes_stops_waits_and_accelerates_within_the_limit():
    wp = flight_path(START, VIA, turn_deg=90.0, speed=12.0, bank_deg=25.0, leg_out=300.0, hover_s=10.0)
    v, accel, _ = kinematics(wp)
    assert accel.max() < 1.05 * G * np.tan(np.radians(25.0))
    still = (v < 0.05) * np.diff(wp[:, 0])
    assert still.sum() == pytest.approx(10.0, abs=0.5)
    assert np.linalg.norm(wp[v.argmin(), 1:3] - VIA[:2]) < 1.0
    assert v.max() == pytest.approx(12.0, rel=0.01)


def test_maneuver_scenario_uses_model_speeds_and_the_same_geometry_for_every_variant():
    real = maneuver_targets(gust_ms=0.0)
    plain = maneuver_targets(real_speed=False, smooth=False, hover=False, gust_ms=0.0)
    assert [t.model for t in real] == SWARM_MODELS == [t.model for t in plain]
    for a, b, s in zip(real, plain, swarm_targets()):
        assert a.wp[0] == pytest.approx(b.wp[0]) and a.wp[0] == pytest.approx(s.wp[0])   # той самий старт і час появи
        assert kinematics(a.wp)[0].max() == pytest.approx(FLIGHT[a.model]["cruise_ms"], rel=0.01)
        assert 13.9 < kinematics(b.wp)[0].max() < 20.1
    assert np.array_equal(maneuver_targets()[3].wp, maneuver_targets()[3].wp)   # відтворюваність


def test_gusts_shake_the_path_without_letting_it_drift_away():
    calm, windy = maneuver_targets(gust_ms=0.0), maneuver_targets(gust_ms=1.0)
    for a, b in zip(calm, windy):
        assert a.wp[:, 0] == pytest.approx(b.wp[:, 0])
        off = np.linalg.norm(a.wp[:, 1:] - b.wp[:, 1:], axis=1)
        assert 0.3 < off.max() < 15 and off[0] == 0


def test_recording_has_the_maneuver_scenario():
    events, truth, _ = simulate_recording(targets="maneuver", duration=40.0)
    assert {r["id"] for r in truth} >= {"S0", "S1"} and events


def test_tracker_with_radar_keeps_every_maneuvering_target():
    """Регресія: справжні швидкості (Герань 50 м/с), дуги, зависання й пориви трекер із радаром тримає без загублених цілей."""
    events, truth, sensors = simulate_recording(targets="maneuver", seed=1)
    r = evaluate_files(events, truth_set(truth), sensors=sensors)
    assert r["never_found"] == 0 and r["missed_pct"] < 5 and r["id_switches"] <= 6
