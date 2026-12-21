"""Дрон із кільцевим крилом: тихіший для мікрофона, може летіти без радіо (оптоволокно), а радар бачить його за розміром."""
from collections import Counter

import numpy as np
import pytest

from dronewatch.fusion.detection import SIZES
from dronewatch.fusion.metrics import Scorer
from dronewatch.fusion.motion import RING, ring_wing_targets
from dronewatch.fusion.sim import Target, default_sensors, simulate
from dronewatch.service import ring_bench
from dronewatch.service.evaluate import build_parser, simulate_recording

LINE = [(0, 1000, 0, 60), (100, -1000, 0, 60)]   # прямо крізь усе покриття, 20 м/с


def clean_sensors():
    sensors = default_sensors()
    for s in sensors:
        s.clutter_rate = 0.0
    return sensors


# ---------- що дрон випромінює ----------
def test_quieter_drone_is_heard_as_if_it_were_farther_by_the_square_law():
    ac = default_sensors()[2]
    r = np.array([200.0, 400.0, 700.0])
    assert ac.pd_at(r, emit=0.1) == pytest.approx(ac.pd_at(r * np.sqrt(10)))   # звук: −10 дБ = відстань у √10 разів більша
    assert ac.sigma_at(500.0, emit=0.1) == pytest.approx(ac.sigma_at(500.0 * np.sqrt(10)))


def test_radar_ignores_what_the_drone_emits():
    radar = default_sensors()[0]
    assert radar.pd_at(1200.0, emit=0.0) == pytest.approx(radar.pd_at(1200.0))


def detections(target, seed=1):
    return [(name, t) for t, dets, _ in simulate(clean_sensors(), [target], duration=100, seed=seed) for name, _ in dets]


def test_quiet_drone_is_heard_only_closer():
    def heard_far(tg):   # скільки разів мікрофон (у (-300, 200)) почув дрон далі 500 м від себе
        return sum(1 for seed in (1, 2, 3) for name, t in detections(tg, seed)
                   if name == "ac1" and np.linalg.norm(tg.pos(t)[:2] - (-300, 200)) > 500)

    loud, quiet = heard_far(Target("L", LINE)), heard_far(Target("Q", LINE, loud=0.1))
    assert loud > 20 and quiet < loud / 4


def test_drone_without_radio_is_invisible_to_rf_but_not_to_the_others():
    seen = Counter(name for name, _ in detections(Target("F", LINE, radio=0.0)))
    assert seen["rf1"] == 0 and seen["radar1"] > 50 and seen["ac1"] > 10


def test_an_ordinary_drone_emits_like_the_reference():
    tg = Target("D", LINE)
    assert (tg.loud, tg.radio) == (1.0, 1.0)
    assert detections(tg) == detections(Target("D", LINE, loud=1.0, radio=1.0))


# ---------- сценарій: заходи на об'єкт ----------
def test_ring_wing_profile_says_what_is_known_and_what_is_assumed():
    assert RING["sources"] and all(u.startswith("https://") for u in RING["sources"])
    assert "cruise_ms" in RING["assumed"] and RING["cruise_ms"] > 0


def test_attack_runs_start_far_from_the_object_and_end_on_the_ground_near_it():
    runs = ring_wing_targets(4, seed=3)
    assert len(runs) == 4
    for tg in runs:
        start, end = tg.wp[0], tg.wp[-1]
        assert np.hypot(*start[1:3]) == pytest.approx(RING["start_m"])
        assert end[3] == 0.0 and np.hypot(*end[1:3]) <= RING["aim_m"]
        assert RING["alt_m"][0] <= start[3] <= RING["alt_m"][1]
        v = np.linalg.norm(np.diff(tg.wp[:, 1:4], axis=0), axis=1) / np.diff(tg.wp[:, 0])
        assert v == pytest.approx(RING["cruise_ms"])   # і в крейсері, і в пікіруванні


def test_attack_runs_come_from_different_sides_one_after_another():
    runs = ring_wing_targets(4, seed=3)
    bearings = sorted(np.degrees(np.arctan2(tg.wp[0, 2], tg.wp[0, 1])) % 360 for tg in runs)
    gaps = np.diff([*bearings, bearings[0] + 360])
    assert gaps.min() > 45
    assert np.all(np.diff([tg.wp[0, 0] for tg in runs]) == RING["stagger_s"])


def test_attack_runs_carry_size_loudness_and_radio():
    (tg,) = ring_wing_targets(1, size="nano", quiet_db=10.0, fiber=True)
    assert tg.rel == SIZES["nano"] and tg.loud == pytest.approx(0.1) and tg.radio == 0.0
    (tg,) = ring_wing_targets(1)
    assert (tg.rel, tg.loud, tg.radio) == (SIZES["micro"], 1.0, 1.0)


def test_same_seed_gives_same_paths_whatever_the_drone_emits():
    a, b = ring_wing_targets(3, seed=5), ring_wing_targets(3, seed=5, size="mini", quiet_db=20.0, fiber=True)
    assert all(np.array_equal(x.wp, y.wp) for x, y in zip(a, b, strict=True))


# ---------- метрика: скільки часу між тривогою й ударом ----------
def test_scorer_tells_how_long_before_the_end_of_its_path_a_drone_got_its_first_alarm():
    sc = Scorer()
    for t in range(11):
        truth = {"D": np.array([100.0 - 10 * t, 0.0, 50.0]), "E": np.array([0.0, 900.0, 50.0])}
        sc.step(float(t), {1: truth["D"] + 5.0}, truth, alarms=[1] if t in (4, 6) else [])
    r = sc.summary()
    assert r["warning_s"] == {"D": 6.0}   # перша тривога на 4 с, шлях скінчився на 10 с
    assert r["never_alarmed"] == 1        # на E тривоги не було


def test_false_alarm_gives_no_warning():
    sc = Scorer()
    for t in range(5):
        sc.step(float(t), {1: np.array([500.0, 500.0, 50.0])}, {"D": np.array([0.0, 0.0, 50.0])}, alarms=[1])
    r = sc.summary()
    assert r["warning_s"] == {} and r["never_alarmed"] == 1


# ---------- запис і CLI ----------
def test_recording_takes_ready_targets_and_a_chosen_sensor_set():
    sensors = [s for s in default_sensors() if s.kind != "radar"]
    events, truth, used = simulate_recording(targets=ring_wing_targets(2), sensors=sensors, duration=200.0)
    assert used is sensors
    assert {e["sensor_id"] for e in events} == {"rf1", "ac1"}
    assert {r["id"] for r in truth} == {"R0", "R1"}


def test_recording_has_the_ring_scenario():
    _, truth, _ = simulate_recording(targets="ring", duration=200.0)
    assert {r["id"] for r in truth} == {"R0", "R1", "R2", "R3"}
    assert build_parser().parse_args(["simulate", "--out", "x", "--scenario", "ring"]).scenario == "ring"


# ---------- стенд ----------
def test_bench_alarms_early_on_an_ordinary_radio_drone_when_there_is_a_radar():
    runs = ring_bench.bench("full", size="micro", quiet_db=0.0, fiber=False, seed=1)
    assert len(runs) == 4 and all(d["warning_s"] is not None for d in runs)
    assert min(d["warning_s"] for d in runs) > 20 and min(d["alarm_m"] for d in runs) > 400


def test_bench_without_radar_is_blind_to_a_quiet_drone_on_fibre():
    runs = ring_bench.bench("no-radar", size="micro", quiet_db=20.0, fiber=True, seed=1)
    assert all(d["warning_s"] is None and d["alarm_m"] is None for d in runs)


def test_bench_summary_pools_drones():
    s = ring_bench.summarize([{"warning_s": 30.0, "alarm_m": 700.0}, {"warning_s": 10.0, "alarm_m": 250.0},
                              {"warning_s": None, "alarm_m": None}])
    assert s == {"drones": 3, "alarmed": 2, "warning_median_s": 20.0, "warning_min_s": 10.0, "alarm_m_median": 475.0}
