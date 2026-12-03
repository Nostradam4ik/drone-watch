"""Швидкі (реактивні) цілі: новий трек не знає швидкості, тож друга детекція радара летить повз звичайний gate."""
import numpy as np
import pytest

from dronewatch.fusion.sim import Target, make_sensor, simulate
from dronewatch.fusion.tracker import Tracker


def radar_hits(radar, positions, dt=0.5):
    """Точні (без шуму) заміри радара в заданих точках, по одному на скан; None = радар цього скану не побачив."""
    tracker = Tracker([radar])
    for k, pos in enumerate(positions):
        dets = [] if pos is None else [(radar.name, radar.h(np.concatenate([pos, np.zeros(3)])))]
        tracker.step(k * dt, dets)
    return tracker


def line(speed, n, start=(-600.0, 300.0, 150.0), dt=0.5):
    return [np.array(start) + np.array([speed * dt * k, 0.0, 0.0]) for k in range(n)]


@pytest.mark.parametrize(("type_id", "kmh"), [
    ("radar-long", 600), ("radar-long", 1000), ("radar-mid", 450), ("radar-mid", 1000), ("robin-iris", 600),
])
def test_fast_target_gets_one_confirmed_track_with_its_real_speed(type_id, kmh):
    """Увесь прольіт крізь зону з шумом, пропусками й хибними спрацюваннями симулятора."""
    radar = make_sensor(type_id, "radar1", 0, 0)
    v, half = kmh / 3.6, 0.9 * radar.max_range
    flight = Target("T", [(0.0, -half, 300.0, 150.0), (2 * half / v, half, 300.0, 150.0)])
    firsts = []
    for seed in range(5):
        tracker = Tracker([radar])
        ids, first, speed = set(), None, 0.0
        for t, dets, truth in simulate([radar], [flight], duration=2 * half / v, seed=seed):
            tracker.step(t, dets)
            for tr in tracker.confirmed():
                if "T" in truth and np.linalg.norm(tr.x[:3] - truth["T"]) < 200:
                    ids.add(tr.id)
                    first = t if first is None else first
                    speed = float(np.linalg.norm(tr.x[3:5]))
        assert len(ids) == 1, f"seed {seed}: треки {ids}"
        firsts.append(first)
        assert speed == pytest.approx(v, rel=0.1), f"seed {seed}"
    # зазвичай як повільна ціль; у seed 4 радар пропускає 5 з 9 перших сканів, і повільна там чекає 5 с
    assert np.median(firsts) <= 2.5 and max(firsts) <= 8.0, firsts


def test_fast_target_is_picked_up_even_if_the_second_scan_missed_it():
    positions = line(170.0, 8)
    positions[1] = None
    tracker = radar_hits(make_sensor("radar-mid", "radar1", 0, 0), positions)
    assert len(tracker.confirmed()) == 1
    assert np.linalg.norm(tracker.confirmed()[0].x[3:5]) == pytest.approx(170.0, rel=0.1)


def test_two_returns_further_apart_than_any_drone_flies_are_not_joined():
    a, b = np.array([-400.0, 300.0, 150.0]), np.array([100.0, 300.0, 150.0])   # 500 м за 0,5 с = 3600 км/год
    tracker = radar_hits(make_sensor("radar-mid", "radar1", 0, 0), [a, b])
    assert len(tracker.tracks) == 2


def test_a_track_with_two_radar_hits_is_not_dragged_to_a_distant_return():
    """Швидкість такого треку вже виміряна: далека детекція це інший об'єкт, а не той самий, що раптом стрибнув."""
    here = np.array([-400.0, 300.0, 150.0])
    tracker = radar_hits(make_sensor("radar-mid", "radar1", 0, 0), [here, here, here + np.array([80.0, 0.0, 0.0])])
    assert len(tracker.tracks) == 2
    assert np.linalg.norm(tracker.tracks[0].x[:3] - here) < 10


def test_fast_target_is_picked_up_by_a_radar_that_reports_once_a_second():
    """Радар на 1 Гц і scan_dt 1 с: між двома відмітками минає секунда."""
    tracker = radar_hits(make_sensor("radar-mid", "radar1", 0, 0), line(170.0, 7, dt=1.0), dt=1.0)
    assert len(tracker.confirmed()) == 1
    assert np.linalg.norm(tracker.confirmed()[0].x[3:5]) == pytest.approx(170.0, rel=0.1)


def test_once_the_radar_reports_without_the_object_a_later_distant_return_is_not_joined():
    """Радар озвався (бачив інше) і цієї відмітки не повторив: пізніше «склеювати» її з далекою було б вгадуванням."""
    a = np.array([-400.0, 300.0, 150.0])
    radar = make_sensor("radar-mid", "radar1", 0, 0)
    tracker = Tracker([radar])
    for k, pos in enumerate([a, np.array([500.0, -600.0, 100.0]), a + np.array([170.0, 0.0, 0.0])]):
        tracker.step(k * 0.5, [("radar1", radar.h(np.concatenate([pos, np.zeros(3)])))])
    assert len(tracker.tracks) == 3
    assert all(np.linalg.norm(tr.x[3:5]) < 1.0 for tr in tracker.tracks)


def test_a_return_more_than_a_second_later_is_not_joined():
    a = np.array([-400.0, 300.0, 150.0])
    tracker = radar_hits(make_sensor("radar-mid", "radar1", 0, 0), [a, None, None, a + np.array([250.0, 0.0, 0.0])])
    assert len(tracker.tracks) == 2
