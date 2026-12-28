"""Радар, повільніший за scan_dt (1 Гц при scan_dt 0,5 с): скани між його оглядами не є пропусками цілі."""
import math

import numpy as np
import pytest

from dronewatch.fusion.sim import make_sensor
from dronewatch.fusion.tracker import Tracker
from dronewatch.service import config
from dronewatch.service import evaluate as ev
from dronewatch.service.engine import math_to_compass

DT = 0.5
HERE = np.array([-300.0, 300.0, 100.0])


def slow_radar(period=1.0):
    radar = make_sensor("radar-mid", "radar1", 0, 0)
    radar.period = period
    return radar


def seen(radar, pos):
    return (radar.name, radar.h(np.concatenate([pos, np.zeros(3)])))


def run(radar, positions, *, every=2):
    """Радар дає відмітку на кожному `every`-му скані; None = на цьому огляді цілі не побачив. Повертає трекер і по сканах
    номери підтверджених треків та їхні пропуски."""
    tracker, frames = Tracker([radar]), []
    for k, pos in enumerate(positions):
        dets = [seen(radar, pos)] if k % every == 0 and pos is not None else []
        tracker.step(k * DT, dets, heard={radar.name} if dets else set())
        frames.append([(tr.id, tr.misses) for tr in tracker.confirmed()])
    return tracker, frames


@pytest.mark.parametrize("speed", [10.0, 170.0])
def test_a_one_hertz_radar_confirms_one_track_and_it_never_looks_missed_between_sweeps(speed):
    positions = [HERE + np.array([speed * DT * k, 0.0, 0.0]) for k in range(16)]
    tracker, frames = run(slow_radar(), positions)
    first = next(k for k, f in enumerate(frames) if f)
    assert first <= 8, "чотири огляди радара, як і в радара з періодом scan_dt"
    assert {tuple(f) for f in frames[first:]} == {((frames[first][0][0], 0),)}
    assert np.linalg.norm(tracker.confirmed()[0].x[3:5]) == pytest.approx(speed, rel=0.1)


def test_without_a_declared_period_nothing_changes():
    _, frames = run(slow_radar(period=0.0), [HERE] * 16)
    assert not any(frames)


def test_a_sweep_that_arrives_one_scan_late_does_not_break_confirmation():
    radar, tracker = slow_radar(), Tracker([slow_radar()])
    times = {0, 2, 5, 6, 9, 10}   # номери сканів із відміткою: огляди «дрижать» на пів секунди
    for k in range(12):
        tracker.step(k * DT, [seen(radar, HERE)] if k in times else [])
    assert len(tracker.confirmed()) == 1


def test_a_lost_target_is_dropped_after_about_six_missed_sweeps():
    positions = [HERE] * 12 + [None] * 24
    _, frames = run(slow_radar(), positions)
    gone = next(k for k in range(12, len(frames)) if not frames[k])
    assert 5.0 <= (gone - 10) * DT <= 7.0   # остання відмітка на скані 10


def test_the_service_takes_the_period_from_the_config():
    cfg = config.Config(mode="demo", sensors=[{"id": "r", "type": "radar", "position": [0, 0], "max_range": 1500, "period_s": 1.0}])
    sensors = config.build_sensors(cfg)
    assert sensors[0].period == 1.0
    clock = ev._Clock(1000.0)
    engine = ev.engine_for(sensors, clock, scan_dt=DT)
    z = sensors[0].h(np.concatenate([HERE, np.zeros(3)]))
    for k in range(1, 13):
        clock.now = 1000.0 + k * DT
        engine.ingest([{"sensor_id": "r", "ts": clock.now, "range_m": float(z[0]), "azimuth_deg": math_to_compass(float(z[1])),
                        "elevation_deg": math.degrees(float(z[2]))}] if k % 2 else [])
        engine.tick()
    assert len(engine.tracker.confirmed()) == 1


# ---------- повільний радар разом із RF: пеленги приходять щоскану, а радар мовчить між оглядами ----------
def with_rf(period, *, blind_after=None, radar_sees=True, seconds=60.0, seed=1, fast=None):
    """Один дрон, радар раз на period секунд і два RF щоскану. Повертає номери підтверджених треків по сканах.
    fast: ще один радар на кожен скан, що цілі не бачить: "silent" (без звʼязку) чи "on air"."""
    rng = np.random.default_rng(seed)
    radar, rfs = slow_radar(period), [make_sensor("rf", "rf1", 500, -300), make_sensor("rf", "rf2", -500, -300)]
    others = [make_sensor("radar-mid", "fast", 0, 0)] if fast else []
    tracker, frames = Tracker([radar, *others, *rfs]), []
    for k in range(int(seconds / DT)):
        t = k * DT
        pos = HERE + np.array([12.0 * t, 0, 0])
        looks = k % round(period / DT) == 0 and radar_sees and (blind_after is None or t < blind_after)
        dets = [(s.name, s.h(np.concatenate([pos, np.zeros(3)])) + rng.normal(0, s.sigma)) for s in ([radar] if looks else []) + rfs]
        tracker.step(t, dets, heard={radar.name, "rf1", "rf2"} | ({"fast"} if fast == "on air" else set()))
        frames.append([tr.id for tr in tracker.confirmed()])
    return frames


@pytest.mark.parametrize("seed", range(1, 5))
@pytest.mark.parametrize("period", [1.0, 2.0, 3.0, 4.0])
def test_bearings_between_the_looks_of_a_slow_radar_do_not_kill_the_track(period, seed):
    """Зайвий датчик не має шкодити: раніше радар раз на 4 с із RF губив трек через 3 с після кожного огляду."""
    frames = with_rf(period, seed=seed)
    first = next(k for k, f in enumerate(frames) if f)
    assert first * DT <= 2 * period + 3
    kept = max({i for f in frames for i in f}, key=lambda i: sum(i in f for f in frames))
    assert sum(kept in f for f in frames[first:]) >= 0.95 * len(frames[first:])


@pytest.mark.parametrize("period", [2.0, 4.0])
def test_a_track_the_slow_radar_stopped_seeing_is_dropped_after_its_overdue_look(period):
    frames = with_rf(period, blind_after=24.5)
    last_look = 24.0
    gone = next(k for k in range(int(last_look / DT), len(frames)) if not frames[k]) * DT
    assert last_look + max(3.0, 1.25 * period) <= gone <= last_look + max(3.0, 1.25 * period) + 1   # 3 с: як за радара щоскану


def test_a_crossing_of_bearings_the_slow_radar_never_saw_does_not_live_longer():
    """Хибний перетин пеленгів радар не бачив жодного разу: поблажка за розкладом не для нього."""
    lived = with_rf(4.0, radar_sees=False)
    assert not any(lived)


def test_a_silent_fast_radar_is_no_evidence_against_a_track_of_the_slow_one():
    """Радар без звʼязку нічого не доводить, доки його ще не визнано відмовленим."""
    assert with_rf(4.0, seconds=16, fast="silent") == with_rf(4.0, seconds=16)


def test_a_fast_radar_on_air_that_sees_nothing_still_kills_the_track():
    frames = with_rf(4.0, seconds=16, blind_after=0.5, fast="on air")
    assert not frames[-1]
