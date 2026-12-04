"""Час вимірювання всередині скану: відмітки приходять із різними `ts`, а трекер працює раз на scan_dt."""
import math

import numpy as np
import pytest

from dronewatch.fusion.sim import make_sensor
from dronewatch.service import evaluate as ev
from dronewatch.service.engine import math_to_compass

DT = 0.5


def fly(type_id, kmh, *, age=lambda rng: rng.uniform(0.0, DT), seed=0, seconds=12.0):
    """Ціль летить прямо повз радар; точні (без шуму) відмітки, кожна виміряна за `age` секунд до скану. Повертає по сканах
    (номери підтверджених треків, похибка найближчого, його швидкість) після розгону 4 с."""
    radar = make_sensor(type_id, "r", 0, 0)
    v, rng = kmh / 3.6, np.random.default_rng(seed)
    start = np.array([-v * seconds / 2, 300.0, 150.0])

    def pos(t):
        return start + np.array([v * t, 0.0, 0.0])

    clock = ev._Clock(1000.0)
    engine = ev.engine_for([radar], clock, scan_dt=DT)
    out = []
    for k in range(1, int(seconds / DT) + 1):
        t = k * DT
        a = age(rng)
        z = radar.h(np.concatenate([pos(t - a), np.zeros(3)]))
        clock.now = 1000.0 + t
        engine.ingest([{"sensor_id": "r", "ts": clock.now - a, "range_m": float(z[0]),
                        "azimuth_deg": math_to_compass(float(z[1])), "elevation_deg": math.degrees(float(z[2]))}])
        engine.tick()
        if t >= 4.0:
            tracks = engine.tracker.confirmed()
            near = min(tracks, key=lambda tr: np.linalg.norm(tr.x[:3] - pos(t)), default=None)
            out.append((tuple(tr.id for tr in tracks),
                        float(np.linalg.norm(near.x[:3] - pos(t))) if near else math.inf,
                        float(np.linalg.norm(near.x[3:5])) if near else math.nan))
    return out


@pytest.mark.parametrize(("type_id", "kmh"), [("robin-iris", 60), ("robin-iris", 600), ("radar-mid", 1000)])
def test_returns_taken_at_different_moments_make_one_accurate_track(type_id, kmh):
    for seed in range(3):
        frames = fly(type_id, kmh, seed=seed)
        assert len({ids for ids, _, _ in frames}) == 1 and len(frames[0][0]) == 1, f"seed {seed}: {[f[0] for f in frames]}"
        assert max(err for _, err, _ in frames) < 8.0, f"seed {seed}"
        assert frames[-1][2] == pytest.approx(kmh / 3.6, rel=0.03), f"seed {seed}"


def test_a_sensor_clock_far_behind_cannot_shift_the_track_more_than_one_scan_of_flight():
    """Відмітка свіжа, а годинник датчика відстає на 1,5 с: виправляємо щонайбільше на scan_dt, а не на всі 1,5 с."""
    radar = make_sensor("radar-mid", "r", 0, 0)
    clock = ev._Clock(1000.0)
    engine = ev.engine_for([radar], clock, scan_dt=DT)
    v = 20.0
    for k in range(1, 21):
        t = k * DT
        z = radar.h(np.array([-300.0 + v * t, 300.0, 150.0, 0, 0, 0]))
        clock.now = 1000.0 + t
        engine.ingest([{"sensor_id": "r", "ts": clock.now - 1.5, "range_m": float(z[0]),
                        "azimuth_deg": math_to_compass(float(z[1])), "elevation_deg": math.degrees(float(z[2]))}])
        engine.tick()
    (track,) = engine.tracker.confirmed()
    assert track.x[0] - (-300.0 + v * t) == pytest.approx(v * DT, abs=1.0)
