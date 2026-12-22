"""Спільна привʼязка пеленгів без живого радара: частки, оновлення трека, коли вмикається."""
import copy
import itertools

import numpy as np
import pytest

from dronewatch.fusion import tracker as T
from dronewatch.fusion.models import Sensor
from dronewatch.fusion.sim import default_sensors, simulate, swarm_targets
from dronewatch.service.engine import Engine
from dronewatch.service.evaluate import _Clock
from dronewatch.service.zones import Zone


def bearing(name="rf1", pos=(0, 0, 0), label="rf", pd=0.7, clutter=0.3):
    return Sensor(name, "bearing", pos, (np.radians(5),), pd, 1800, clutter, label)


def track(x=(500.0, 0.0, 60.0, 0.0, 10.0, 0.0)):
    return T.Track(np.array(x, float), np.diag([60.0 ** 2, 60 ** 2, 100 ** 2, 15 ** 2, 15 ** 2, 15 ** 2]), 0.0, 1)


def exact_shares(ratio):
    """Повний перебір розкладів: трек має не більше одного пеленга, пеленг не більше одного треку."""
    n, m = ratio.shape
    p, total = np.zeros((n, m)), 0.0
    for plan in itertools.product(range(-1, m), repeat=n):
        used = [j for j in plan if j >= 0]
        if len(used) != len(set(used)):
            continue
        w = float(np.prod([ratio[i, j] for i, j in enumerate(plan) if j >= 0]))
        total += w
        for i, j in enumerate(plan):
            if j >= 0:
                p[i, j] += w
    return p / total


def test_shares_match_full_enumeration():
    rng = np.random.default_rng(5)
    errors = []
    for _ in range(60):
        ratio = 10 ** rng.uniform(-2, 2, (rng.integers(1, 5), rng.integers(1, 5))) * (rng.random() < 0.8)
        ratio[rng.random(ratio.shape) < 0.3] = 0.0   # поза воротами
        p = T.association_shares(ratio)
        assert (p >= 0).all() and (p[ratio == 0] == 0).all()
        assert (p.sum(axis=1) <= 1 + 1e-9).all() and (p.sum(axis=0) <= 1 + 1e-2).all()
        errors.append(np.abs(p - exact_shares(ratio)).max())
    assert np.mean(errors) < 0.03 and max(errors) < 0.15
    lone = np.array([[3.0, 0.0, 1.0]])   # один трек: наближення точне
    np.testing.assert_allclose(T.association_shares(lone), exact_shares(lone), atol=1e-9)


@pytest.mark.parametrize("label", ["rf", "acoustic"])
@pytest.mark.parametrize("age", [0.0, 0.4])
def test_certain_share_equals_ordinary_update(label, age):
    s, z = bearing(label=label), np.array([0.05])
    a, b = track(), track()
    a.update(s, z, 1.0, age)
    assert b.update_shared(s, z[None], np.array([age]), np.array([1.0]), 0.05, 1.0)
    np.testing.assert_allclose(b.x, a.x, rtol=1e-9)
    np.testing.assert_allclose(b.P, a.P, rtol=1e-9, atol=1e-6)
    np.testing.assert_allclose(b.mu, a.mu, rtol=1e-9)
    assert (b.hit_w, b.updated, b.kinds) == (a.hit_w, a.updated, a.kinds)


def test_each_bearing_is_compared_with_its_own_age():
    s, tr = bearing(), track((500.0, 0.0, 60.0, 0.0, 60.0, 0.0))
    ages = np.array([0.0, 0.5])
    zs = s.h_ages(tr.x, ages)   # обидва пеленги точно там, де ціль була у свою мить
    before = tr.x.copy()
    assert tr.update_shared(s, zs, ages, np.array([0.5, 0.5]), 0.05, 1.0)
    np.testing.assert_allclose(tr.x, before, atol=1e-6)


def test_doubt_keeps_track_between_targets_and_uncertain():
    s, zs, ages = bearing(), np.array([[-0.1], [0.1]]), np.zeros(2)
    sure, torn = track(), track()
    assert sure.update_shared(s, zs, ages, np.array([0.0, 1.0]), 0.05, 1.0)
    assert torn.update_shared(s, zs, ages, np.array([0.5, 0.5]), 0.05, 1.0)
    assert abs(torn.x[1]) < 1e-6 < sure.x[1]
    assert torn.P[1, 1] > sure.P[1, 1]
    for tr in (sure, torn):
        np.testing.assert_allclose(tr.P, tr.P.T, atol=1e-6)
        assert np.linalg.eigvalsh(tr.P).min() > 0


@pytest.mark.parametrize("pd", [0.0, 0.7, 1.0])
@pytest.mark.parametrize("clutter", [0.0, 0.3])
def test_extreme_sensor_figures_stay_finite(pd, clutter):
    tk = T.Tracker([bearing(pd=pd, clutter=clutter), bearing("rf2", (0, 800, 0), pd=pd, clutter=clutter)])
    x = np.array([500.0, 300.0, 60.0, 0, 0, 0])
    for k in range(8):
        tk.step(k * 0.5, [(s.name, s.h(x) + d) for s in tk.sensors.values() for d in (0.0, 0.02)])
    assert tk.confirmed()
    assert all(np.isfinite(tr.x).all() and np.isfinite(tr.P).all() for tr in tk.tracks)


def test_broken_shared_update_falls_back_to_ordinary_one(monkeypatch):
    s, tr = bearing(), track()
    before = copy.deepcopy(tr)
    assert not tr.update_shared(s, np.array([[0.1]]), np.zeros(1), np.array([1.0]), float("nan"), 1.0)
    assert not tr.update_shared(s, np.array([[np.nan]]), np.zeros(1), np.array([1.0]), 0.05, 1.0)
    np.testing.assert_array_equal(tr.x, before.x)
    assert not tr.updated

    plain, broken = [T.Tracker([bearing(), bearing("rf2", (0, 800, 0))]) for _ in range(2)]
    monkeypatch.setattr(plain, "_radar_blind", lambda: False)
    monkeypatch.setattr(T, "association_shares", lambda ratio: np.full_like(ratio, np.nan))
    x = np.array([500.0, 300.0, 60.0, 0, 0, 0])
    for k in range(8):
        for tk in (plain, broken):
            tk.step(k * 0.5, [(q.name, q.h(x)) for q in tk.sensors.values()])
    assert plain.confirmed()
    assert [tr.x.tolist() for tr in plain.tracks] == [tr.x.tolist() for tr in broken.tracks]


def states(tk):
    return [(tr.id, tr.state, tr.misses, tr.x.tolist(), tr.P.tolist(), tr.mu.tolist()) for tr in tk.tracks]


def test_live_radar_keeps_the_old_path_and_failure_switches_it(monkeypatch):
    sensors = [*default_sensors(), bearing("rf2", (-500, -300, 0)), bearing("rf3", (0, 550, 0))]
    new, old = T.Tracker(copy.deepcopy(sensors)), T.Tracker(copy.deepcopy(sensors))
    monkeypatch.setattr(old, "_radar_blind", lambda: False)
    differed = False
    for t, dets, _ in simulate(sensors, swarm_targets(), duration=60, seed=4):
        down = {"radar1"} if t >= 30 else set()
        if down:
            dets = [d for d in dets if d[0] != "radar1"]
        for tk in (new, old):
            tk.step(t, dets, down=down)
        if t < 30:
            assert states(new) == states(old)
        elif t == 30:
            assert {tr.id for tr in new.tracks} & {tr.id for tr in old.tracks}   # треки пережили перемикання
        differed |= states(new) != states(old)
    assert differed


def test_engine_shares_bearings_only_while_radar_is_lost():
    clock = _Clock(1000.0)
    engine = Engine(default_sensors(), [Zone("z", 1500, "WARNING")], clock=clock, sensor_timeout_s=5)
    try:
        seen = []
        for _ in range(40):
            quiet = 10 <= clock.now - 1000 < 17
            engine.ingest([{"sensor_id": s, "ts": clock.now, "heartbeat": True} for s in engine.sensors if not (quiet and s == "radar1")])
            engine.tick()
            seen.append((clock.now - 1000, engine.tracker._radar_blind()))
            clock.now += 0.5
        assert not any(blind for t, blind in seen if t < 14.5 or t >= 17.5)
        assert any(blind for t, blind in seen)
    finally:
        engine.close()
