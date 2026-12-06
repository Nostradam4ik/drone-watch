"""Ймовірність виявлення й шум залежать від відстані та розміру дрона (радарне рівняння, ціль Swerling I)."""
import math

import numpy as np
import pytest

from dronewatch.fusion import detection
from dronewatch.fusion.sim import Target, make_sensor, simulate
from dronewatch.service.catalog import DRONES
from dronewatch.service.coverage import coverage


def test_pd_equals_the_catalog_value_at_the_datasheet_range():
    for tid in ("robin-iris", "radar-mid", "rf", "acoustic"):
        s = make_sensor(tid, "s", 0, 0)
        assert s.pd_at(s.max_range) == pytest.approx(s.pd, abs=1e-9)


def test_pd_rises_closer_and_falls_beyond_like_swerling_one():
    s = make_sensor("radar-mid", "r", 0, 0)          # pd 0.9 на 1500 м, Pfa 1e-6
    snr_ref = math.log(detection.PFA) / math.log(0.9) - 1
    assert snr_ref == pytest.approx(130.1, abs=0.1)  # 21 дБ
    assert s.pd_at(750) > 0.99
    assert s.pd_at(3000) == pytest.approx(detection.PFA ** (1 / (1 + snr_ref / 16)), rel=1e-9)   # R⁴: удвічі далі, сигнал /16
    assert s.pd_at(3000) == pytest.approx(0.22, abs=0.01)


def test_iris_sees_a_nano_drone_at_its_datasheet_range_with_the_same_pd():
    """Таблиця IRIS: мікро 3,1 км, нано 1,1 км. Клас нано виведено саме з неї, тож на 1,1 км імовірність та сама, що в мікро на 3,1."""
    s = make_sensor("robin-iris", "r", 0, 0)
    nano = detection.SIZES["nano"]
    assert s.pd_at(1100, nano) == pytest.approx(s.pd_at(3100), rel=1e-6)
    # на 2 км нано ловиться рідко (≈ 0,34 за скан: SNR 130 · 0,016 · (3,1/2)⁴ ≈ 12), мікро майже завжди
    assert s.pd_at(2000, nano) == pytest.approx(0.343, abs=0.002)
    assert s.pd_at(2000, nano) < detection.PD_SEEN < 0.95 < s.pd_at(2000)


def test_bearing_sensors_do_not_depend_on_drone_size():
    rf = make_sensor("rf", "rf", 0, 0)
    assert rf.pd_at(900, detection.SIZES["nano"]) == rf.pd_at(900)


def test_noise_is_the_datasheet_value_unless_the_signal_is_weaker_than_at_the_reference_point():
    s = make_sensor("robin-iris", "r", 0, 0)
    assert np.allclose(s.sigma_at(500), s.sigma) and np.allclose(s.sigma_at(3100), s.sigma)   # еталон у межах: як у даташиті
    nano = detection.SIZES["nano"]
    ratio = s.sigma_at(2000, nano)[1] / s.sigma[1]
    assert ratio == pytest.approx(math.sqrt(s.snr_at(1100, nano) / s.snr_at(2000, nano)), rel=1e-6) and ratio > 1.5


def test_every_drone_in_the_catalog_has_a_size_class():
    assert all(d["size"] in detection.SIZES for d in DRONES.values())
    assert DRONES["dji-mini-4"]["size"] == "nano" and DRONES["geran-2"]["size"] == "small"
    assert detection.rel_of("dji-mini-4") == detection.SIZES["nano"] and detection.rel_of(None) == 1.0 and detection.rel_of("x") == 1.0


def test_simulated_radar_rarely_sees_a_nano_drone_at_two_kilometres():
    s = make_sensor("robin-iris", "r", 0, 0)
    s.clutter_rate = 0.0
    nano = Target("nano", [(0, 2000, 0, 80), (60, 2000, 0, 80)], model="dji-mini-4")
    micro = Target("micro", [(0, -2000, 0, 80), (60, -2000, 0, 80)], model="dji-mavic-3")
    hits = {"nano": 0, "micro": 0}
    steps = 0
    for _, dets, _ in simulate([s], [nano, micro], duration=60.0, seed=2):
        steps += 1
        for _, z in dets:
            hits["nano" if math.cos(z[1]) > 0 else "micro"] += 1
    assert hits["micro"] / steps > 0.95 and 0.2 < hits["nano"] / steps < 0.5   # нано: ≈ 0,34 за скан


def test_coverage_for_a_nano_drone_is_smaller_and_micro_is_the_default():
    """Зона на всю дальність радара (1500 м). Нано він ловить хоча б через скан (Pd ≥ 0,5) лише до ≈ 860 м:
    SNR(R) = 130 · 0,016 · (1500/R)⁴ ≥ ln(1e-6)/ln(0,5) − 1 ≈ 18,9."""
    from dronewatch.service.engine import Zone
    sensors, zones = [make_sensor("radar-mid", "r1", 0, 0)], [Zone("z", 1400.0, "WARNING", (0.0, 0.0))]
    micro = coverage(sensors, zones)
    assert micro["stats"] == coverage(sensors, zones, target="micro")["stats"] and micro["stats"]["blind"] == 0.0
    nano = coverage(sensors, zones, target="nano")
    expected = 1 - (862 / 1400) ** 2   # частка площі зони за межею ≈ 860 м
    assert nano["stats"]["blind"] == pytest.approx(100 * expected, abs=4) and nano["target"] == "nano"
    with pytest.raises(ValueError):
        coverage(sensors, target="huge")


def test_emulator_detection_probability_falls_with_range():
    from dronewatch.emulator import emulate
    radar = {"kind": "radar", "max_range": 1500}
    assert emulate.pd_at(radar, 1500, 0.85) == pytest.approx(0.85)
    assert emulate.pd_at(radar, 500, 0.85) > 0.99 > emulate.pd_at(radar, 1400, 0.85)
    # пеленговий датчик (RF, звук) приймає випромінювання самого дрона: сигнал падає як R², а не R⁴, тож за межею спадає повільніше
    assert emulate.pd_at({"kind": "bearing", "max_range": 1500}, 3000, 0.85) > emulate.pd_at(radar, 3000, 0.85)


def test_coverage_api_takes_a_drone_size_and_rejects_others(tmp_path):
    from fastapi.testclient import TestClient

    from dronewatch.service import config
    from dronewatch.service.app import app, build_runtime
    from dronewatch.service.dashboard_web import DashboardAccess

    app.state.runtime = build_runtime(config.Config(mode="demo", map=config.MapCfg(buildings=str(tmp_path / "b.npz"),
                                                                                    dem=str(tmp_path / "d.npz"))))
    app.state.access = DashboardAccess()
    c = TestClient(app)
    assert c.get("/api/coverage?target=nano").json()["target"] == "nano"
    assert c.get("/api/coverage").json()["target"] == "micro"
    assert c.get("/api/coverage?target=huge").status_code == 422
