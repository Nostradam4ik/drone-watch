"""Радар швидший за scan_dt (10 Гц при scan_dt 0,5 с): у скані кілька відміток однієї цілі, і вона лишається одним треком."""
import numpy as np
import pytest

from dronewatch.fusion.sim import make_sensor
from dronewatch.fusion.tracker import Tracker

DT = 0.5


def fly(hz: float, speed: float, seed: int, secs: float = 30.0, targets: int = 1, spacing: float = 0.0):
    """Ціль(і) прямою повз радар. Повертає (скільки номерів треків було, макс. підтверджених одночасно, остаточні треки)."""
    rng = np.random.default_rng(seed)
    radar = make_sensor("radar-mid", "r", 0, 0)
    tracker = Tracker([radar])
    per_scan = max(1, round(hz * DT))
    v = np.array([speed, 0.0, 0.0])
    starts = [np.array([-600.0, 300.0 + spacing * k, 100.0]) for k in range(targets)]
    ids: set[int] = set()
    most = 0
    for k in range(int(secs / DT)):
        t = k * DT
        dets, ages = [], []
        for j in range(per_scan):
            age = DT - (j + 1) * DT / per_scan if per_scan > 1 else 0.0
            for s0 in starts:
                pos = s0 + v * (t - age)
                if abs(pos[0]) > 1400:
                    continue
                dets.append(("r", radar.h(np.concatenate([pos, v])) + rng.normal(0, np.array(radar.sigma))))
                ages.append(age)
        tracker.step(t, dets, heard={"r"} if dets else set(), ages=ages)
        most = max(most, len(tracker.confirmed()))
        ids |= {tr.id for tr in tracker.tracks}
    return len(ids), most, tracker.confirmed()


@pytest.mark.parametrize("speed", [10.0, 40.0, 100.0, 170.0])
def test_one_target_stays_one_track_at_ten_hertz(speed):
    """Було 4-15 номерів за політ і до 5 підтверджених одночасно. Тепер, як і на 2 Гц, зрідка викид шуму дає двійника, який за кілька
    сканів зливається, тож міряємо середнє й найгірший випадок, а не кожен скан."""
    runs = [fly(10, speed, seed) for seed in range(20)]
    assert sum(r[0] for r in runs) / len(runs) <= 1.5
    assert max(r[0] for r in runs) <= 3
    assert max(r[1] for r in runs) <= 2
    assert min(r[1] for r in runs) >= 1   # ціль підтверджена в кожному польоті


def test_ten_hertz_gives_the_same_speed_as_two_hertz():
    _, _, fast = fly(10, 40.0, 3)
    _, _, slow = fly(2, 40.0, 3)
    assert np.linalg.norm(fast[0].x[3:5]) == pytest.approx(np.linalg.norm(slow[0].x[3:5]), rel=0.15)


def test_two_targets_far_apart_are_still_two_tracks_at_ten_hertz():
    for seed in range(4):
        _, most, final = fly(10, 40.0, seed, targets=2, spacing=300.0)
        assert len(final) == 2 and most <= 3
