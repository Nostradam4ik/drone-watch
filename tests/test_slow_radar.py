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
