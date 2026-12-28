"""Два дрони поруч: якщо радар дає обом окремі відмітки, трекер веде двох. Дублікат однієї цілі й далі зливається."""
import numpy as np
import pytest

from dronewatch.fusion.models import Sensor
from dronewatch.fusion.tracker import APART_HOLD_S, Tracker

DT = 0.5


def radar(name: str = "r1", pos: tuple[float, float, float] = (0, 0, 0)) -> Sensor:
    return Sensor(name, "radar", pos, (5.0, np.radians(0.7), np.radians(1.5)), 0.9, 1500, 0.0, "radar")


def fly(gap: float, *, radars: list[Sensor] | None = None, seed: int = 1, scans: int = 80, targets: int = 2, copies: int = 1,
        hide=lambda k, i: False, period: float = 0.0) -> Tracker:
    """targets дронів летять поруч (gap метрів між сусідами) на схід, 15 м/с, за 500 м від радара."""
    rng = np.random.default_rng(seed)
    radars = radars or [radar()]
    for s in radars:
        s.period = period
    trk = Tracker(radars)
    for k in range(scans):
        dets = []
        if period and k * DT % period:   # між оглядами радар на звʼязку, але відміток не дає
            trk.step(k * DT, [], heard={s.name for s in radars})
            continue
        for s in radars:
            for i in range(targets):
                if hide(k, i):
                    continue
                p = np.array([-300 + 15 * DT * k, 400 + gap * i, 80.0])
                dets += [(s.name, s.h(np.concatenate([p, np.zeros(3)])) + rng.normal(0, s.sigma))] * copies
        trk.step(k * DT, dets)
    return trk


def confirmed(trk: Tracker) -> list[np.ndarray]:
    return sorted((tr.x[:3] for tr in trk.confirmed()), key=lambda x: float(x[1]))


@pytest.mark.parametrize("seed", range(1, 6))
@pytest.mark.parametrize("gap", [15, 20, 30])
def test_two_drones_the_radar_separates_are_two_tracks(gap, seed):
    got = confirmed(fly(gap, seed=seed))
    assert len(got) == 2
    assert abs(got[1][1] - got[0][1] - gap) < 12


def test_a_missed_detection_does_not_merge_the_pair():
    """Радар раз на кілька сканів не бачить одного з двох: пара вже доведена, тож трек живе далі з тим самим номером."""
    before = {tr.id for tr in fly(15, scans=60).confirmed()}
    after = {tr.id for tr in fly(15, scans=80, hide=lambda k, i: k > 60 and k % 4 == 0 and i == k // 4 % 2).confirmed()}
    assert len(before) == 2 and before == after


@pytest.mark.parametrize("seed", range(1, 6))
def test_one_drone_seen_by_two_radars_is_one_track(seed):
    """Різні радари помиляються по-різному: їхні дві відмітки це не два дрони."""
    assert len(confirmed(fly(0, radars=[radar("r1"), radar("r2", (200, -300, 0))], targets=1, seed=seed))) == 1


@pytest.mark.parametrize("seed", range(1, 6))
def test_a_message_delivered_twice_is_one_track(seed):
    assert len(confirmed(fly(0, targets=1, copies=2, seed=seed))) == 1


def test_a_duplicate_track_of_one_drone_still_merges():
    trk = fly(0, targets=1, scans=40)
    (tr,) = trk.confirmed()
    twin = trk._new_track(tr.x + np.array([6.0, 6, 0, 0, 0, 0]), tr.P.copy(), trk.t)
    twin.state = "CONFIRMED"
    trk.tracks.append(twin)
    s = trk.radars[0]
    trk.step(40 * DT, [(s.name, s.h(np.array([0.0, 400, 80, 0, 0, 0])))])
    assert [t.id for t in trk.confirmed()] == [tr.id]


def test_two_drones_that_became_one_echo_become_one_track_again():
    """Радар перестав розрізняти пару (одна відмітка на двох): за кілька секунд другий трек зникає, а не живе вічно."""
    assert len(fly(15, scans=60).confirmed()) == 2
    assert len(fly(15, scans=100, hide=lambda k, i: k > 60 and i == 1).confirmed()) == 1


@pytest.mark.parametrize("period", [1.0, 2.0])
def test_a_pair_survives_between_the_looks_of_a_slow_radar(period):
    assert len({n for k in range(100, 109) for n in [len(fly(25, scans=k, period=period).confirmed())]} - {2}) == 0


@pytest.mark.parametrize("missed", [0, 1])
@pytest.mark.parametrize("closing", [4.0, 10.0, 30.0])
def test_a_converging_pair_keeps_the_evidence_of_its_last_separate_look(closing, missed):
    """Доказ має діяти, хоч би в тому огляді пара була ще ДАЛІ за межу злиття: зблизились, один пропуск, і другий трек зникав."""
    r = radar()
    trk, last = Tracker([r]), 12
    for k in range(last + 2):
        gap = 20 + closing * DT * (last - k) if k <= last else 20 - closing * DT
        both = [(r.name, r.h(np.array([-300 + 7.5 * k, 400 + gap * i, 80.0, 0, 0, 0]))) for i in range(2)]
        trk.step(k * DT, both if k <= last else [both[1 - missed]])
        if k >= last:
            assert len(trk.confirmed()) == 2, k


def test_the_evidence_does_not_pile_up():
    trk = fly(15, scans=200)
    assert len(trk.confirmed()) == 2
    assert all(len(looks) <= APART_HOLD_S / DT + 1 for tr in trk.tracks for looks in tr.looks.values())
