"""Птахи в симуляторі й хибні тривоги: генератор польоту, хто птаха бачить, класифікація тривог, частота з інтервалом."""
from collections import Counter

import numpy as np
import pytest

from dronewatch.fusion.metrics import Scorer, poisson_ci
from dronewatch.fusion.sim import BIRD, bird_targets, default_sensors, simulate
from dronewatch.service import alarm_bench


# ---------- генератор ----------
def test_bird_groups_arrive_as_poisson_flow_and_fly_like_birds():
    birds = bird_targets(3600, 60, radius=1500, seed=2)
    groups = {b.name.split(".")[0] for b in birds}
    assert 35 <= len(groups) <= 90   # пуассонівський потік із середнім 60 за годину
    lo_rel, hi_rel = BIRD["rcs_m2"][0] / 0.01, BIRD["rcs_m2"][1] / 0.01
    for b in birds:
        assert b.kind == "bird" and lo_rel <= b.rel <= hi_rel
        d = np.diff(b.wp, axis=0)
        v = np.linalg.norm(d[:, 1:3], axis=1) / d[:, 0]
        assert v.max() < 30 and np.median(v) > 4   # птах, а не шахед і не зависання
        assert b.wp[:, 3].min() >= 5
    entered = [np.linalg.norm(b.wp[:, 1:3], axis=1).min() < 1500 for b in birds]
    assert np.mean(entered) > 0.8   # майже всі залітають у коло (решту курс відвів)


def test_flocks_fly_together_and_circling_birds_stay_put():
    birds = bird_targets(3600, 200, radius=1500, seed=5)
    by_group: dict[str, list] = {}
    for b in birds:
        by_group.setdefault(b.name.split(".")[0], []).append(b)
    flocks = [g for g in by_group.values() if len(g) > 1]
    assert flocks and max(len(g) for g in by_group.values()) <= BIRD["flock"][1]
    lead, mate = flocks[0][0], flocks[0][1]
    gap = np.linalg.norm(lead.wp[:, 1:3] - mate.wp[:, 1:3], axis=1)
    assert np.ptp(gap) < 1e-6 and gap[0] <= BIRD["spacing_m"][1] * np.sqrt(BIRD["flock"][1])   # сталий зсув
    spans = [np.ptp(g[0].wp[:, 1:3], axis=0).max() for g in by_group.values()]
    assert min(spans) < 4 * BIRD["circle_radius_m"][1]   # хоч одна група кружляла над точкою, а не летіла транзитом


def test_same_seed_gives_same_birds():
    a, b = bird_targets(600, 100, seed=1), bird_targets(600, 100, seed=1)
    assert [x.name for x in a] == [x.name for x in b] and all(np.array_equal(x.wp, y.wp) for x, y in zip(a, b, strict=True))
    assert [x.name for x in bird_targets(600, 100, seed=2)] != [x.name for x in a] or \
        not np.array_equal(bird_targets(600, 100, seed=2)[0].wp, a[0].wp)


def test_only_radar_sees_birds():
    sensors = default_sensors()
    for s in sensors:
        s.clutter_rate = 0.0
    birds = bird_targets(300, 300, radius=1500, seed=4)
    seen = Counter(name for _, dets, _ in simulate(sensors, birds, duration=300, seed=1) for name, _ in dets)
    assert seen["radar1"] > 100 and seen["rf1"] == 0 and seen["ac1"] == 0


# ---------- метрики ----------
def test_poisson_interval_known_values():
    assert poisson_ci(0) == pytest.approx((0.0, 3.689), abs=1e-3)   # нуль подій: верхня межа ≈3,7
    assert poisson_ci(1) == pytest.approx((0.0253, 5.572), abs=1e-3)
    assert poisson_ci(10) == pytest.approx((4.795, 18.39), abs=1e-2)


def test_alarm_is_true_near_a_drone_bird_near_a_bird_clutter_near_nothing():
    sc = Scorer(gate=50, kinds={"b": "bird"})
    tracks = {1: np.array([0.0, 0, 0]), 2: np.array([1000.0, 0, 0]), 3: np.array([5000.0, 0, 0])}
    truth = {"d": np.array([10.0, 0, 0]), "b": np.array([1010.0, 0, 0])}
    sc.step(0.0, tracks, truth, alarms=[1, 2, 3])
    sc.step(3600.0, tracks, truth)
    s = sc.summary()
    assert s["alarms_by"] == {"drone": 1, "bird": 1, "clutter": 1}
    assert s["hours"] == 1.0 and s["false_alarms"] == 2 and s["false_alarms_per_hour"] == 2.0
    assert s["false_alarms_per_hour_ci95"] == pytest.approx(list(poisson_ci(2)))
    assert s["truth_targets"] == 1 and s["missed_pct"] == 0   # птах не ціль: пропуски лише по дрону
    assert s["other_targets"] == {"bird": 1} and s["other_alarmed"] == {"bird": 1} and s["other_tracks"] == 1


def test_alarm_on_a_duplicate_track_of_a_drone_is_not_false():
    sc = Scorer(gate=50)
    sc.step(0.0, {1: np.array([0.0, 0, 0]), 2: np.array([20.0, 0, 0])}, {"d": np.array([0.0, 0, 0])}, alarms=[1, 2])
    assert sc.summary()["alarms_by"] == {"drone": 2}


def test_alarms_without_truth_are_counted_but_not_judged():
    sc = Scorer()
    sc.step(0.0, {1: np.array([0.0, 0, 0])}, {}, alarms=[1], truth_present=False)
    sc.step(1800.0, {}, {}, truth_present=False)
    s = sc.summary()
    assert s["alarms"] == 1 and s["alarms_per_hour"] == 2.0 and "false_alarms" not in s


# ---------- стенд через справжній Engine ----------
def test_clutter_alone_raises_no_bird_alarms_and_birds_do():
    quiet = alarm_bench.bench("none", 0.0, 300.0, seed=1)
    assert quiet["alarms_by"].get("bird", 0) == 0 and quiet["false_alarms"] <= 1
    birds = alarm_bench.bench("none", 240.0, 240.0, seed=1)
    assert birds["alarms_by"].get("bird", 0) > 0 and birds["other_alarmed"].get("bird", 0) > 0
    assert birds["alarms_by"].get("drone", 0) == 0   # дронів не було: справжніх тривог бути не може


def test_birds_do_not_hide_the_swarm():
    r = alarm_bench.bench("swarm", 400.0, alarm_bench.SWARM_S, seed=1)
    assert r["truth_targets"] == 8 and r["never_found"] == 0
    assert r["alarms_by"].get("drone", 0) >= 8


def test_summary_pools_runs():
    runs = [alarm_bench.bench("none", 300.0, 90.0, seed=s) for s in (1, 2)]
    r = alarm_bench.summarize(runs)
    assert r["hours"] == pytest.approx(sum(x["hours"] for x in runs))
    assert r["false_alarms"] == sum(x["false_alarms"] for x in runs)
    assert r["per_hour"] == pytest.approx(r["false_alarms"] / r["hours"])
    assert r["drones"] == 0 and np.isnan(r["missed_pct"])
