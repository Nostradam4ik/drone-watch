"""Synthetic fixtures only. The published releases are not required by CI."""
import csv
from collections import Counter
from zipfile import ZipFile

import numpy as np
import pytest

from dronewatch.fusion.sim import BIRD
from dronewatch.service import real_tracks as rt
from dronewatch.service import trajectory_bench as bench


def line(seconds=60, v=4):
    t = np.arange(seconds+1, dtype=float)
    return np.column_stack((t, v*t, t*0, t*.1))


@pytest.mark.parametrize("reason", ["missing", "jump", "alt", "clock", "gap"])
def test_split_never_joins_discontinuous_samples(reason):
    path = line()
    if reason == "gap":
        path[30:, 0] += 2
    elif reason == "jump":
        path[30:, 1] += 100
    elif reason == "clock":
        path[30:, 0] -= 1
    elif reason == "alt":
        path[30:, 3] += 50
    else:
        path[30] = np.nan
    a, b = rt.segments(path, bird=False)
    assert a[-1, 0] == 29
    assert b[-1, 0] == (29 if reason == "missing" else 30)
    assert np.all(b[0] == 0)


def test_motion_filters():
    assert not list(rt.segments(line(19), bird=False))
    assert not list(rt.segments(line(60, 0), bird=False))
    assert not list(rt.segments(line(60, 2), bird=True))
    assert len(list(rt.segments(line(20, 1), bird=False))) == 1
    sparse = line(60)[::2]
    assert not list(rt.segments(sparse, bird=True))


def test_pinned_input_required(tmp_path):
    (tmp_path / "dataset.zip").write_bytes(b"not an archive")
    with pytest.raises(ValueError, match="SHA-256"):
        rt.load(tmp_path)


def test_bird_axes_flags_and_formation(tmp_path):
    header = "individuals,only_date,date_in_unix,CoordinatesX(m),CoordinatesY(m),ele,to_impute,to_discard\n"
    body = "".join(f"{i},day,{t},{t*3},{t*4},50,{t==21},False\n" for i in ("a","b") for t in range(41))
    name = "Geronticus_eremita.csv"
    with ZipFile(tmp_path / "dataset.zip", "w") as archive:
        archive.writestr(name, header + body)
        archive.writestr("../outside", "ignored")
    a,b = rt.birds(tmp_path, [name])
    assert a.cluster == b.cluster
    assert a.wp[-1].tolist() == [20, 80, 60, 0]
    assert np.array_equal(a.wp,b.wp)
    assert not (tmp_path.parent / "outside").exists()


def test_hover_excluded_and_time_preserved(tmp_path):
    with (tmp_path / "parameters.csv").open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerows([["flight","route","speed","payload","altitude"],[1,"R1",4,250,25],[2,"H",0,0,10]])
    with ZipFile(tmp_path / "flights.zip", "w") as archive:
        archive.writestr("flights/1.csv", "time,position_x,position_y,position_z\n"+
                         "".join(f"{t},{t*.00004},0,50\n" for t in range(21)))
    sample, = rt.drones(tmp_path)
    assert sample.wp[-1,0] == 20
    assert 4 < rt.speed(sample.wp) < 5
    assert sample.wp[-1,2] == pytest.approx(0)


def test_crossing_clips_at_edges_and_does_not_bridge_reentry():
    wp = np.array([[0,-12,0,0],[2,0,0,2],[4,12,0,4],[6,0,0,6]],float)
    part = bench.crossing(wp,6)
    assert part is not None
    np.testing.assert_allclose(part, [[0,-6,0,1],[1,0,0,2],[2,6,0,3]])
    assert bench.closest_height(part) == 2


def test_paired_paths_keep_motion_and_exposure():
    wp = line(140, 10)
    rng = np.random.default_rng(42)
    birds = bench.bird_pair(wp, rng, Counter())
    assert len({b.wp[-1,0] for b in birds.values()}) == 1
    assert len({b.rel for b in birds.values()}) == 1
    path = birds["recorded"].wp
    assert rt.speed(path) == pytest.approx(10)
    assert path[:,3].min() >= 0
    lo, hi = BIRD["alt_m"]
    assert lo <= bench.closest_height(path) <= hi
    drones = bench.drone_triple(wp, rng)
    assert len({d.wp[-1,0] for d in drones.values()}) == 1
    assert rt.speed(drones["recorded"].wp) == pytest.approx(10)
    for d in drones.values():
        np.testing.assert_allclose(d.pos(d.wp[-1,0]/2)[:2], drones["recorded"].pos(d.wp[-1,0]/2)[:2])
        assert d.wp[:,3].min() == pytest.approx(25)


def test_breaks_require_a_previous_match():
    s = bench.SingleScorer()
    for i, seen in enumerate([False, True, False, False, True, False]):
        s.step(i, {1: np.zeros(3)} if seen else {}, {"one": np.zeros(3)})
    assert s.breaks == 2


def test_equal_subject_weight_and_cluster_resampling():
    v = np.array([[1.,1.],[0.,0.],[0.,np.nan]])
    assert bench.estimates(v, ["a","a","a"]) == [1/3]
    assert bench.estimates(v, ["a","a","b"]) == [1/3,0,.5]
    assert bench.estimates(v * np.nan, ["a","a","b"]) == [None]


def test_failed_placement_is_missing_not_an_alarm_free_flight(monkeypatch):
    def impossible(*args):
        raise bench.NoCrossing("fixture")

    monkeypatch.setattr(bench, "bird_pair", impossible)
    sample = rt.Sample("fixture", "cluster", "slow", line())
    results, rejected, durations = bench.run(11, [sample])
    assert results == [{}]
    assert rejected == {"unplaced_pairs": 1}
    assert durations == [0]


def test_simulated_recording_is_scored_against_one_target():
    result = bench.measure(bench.Target("drone", line(20)), 11)
    assert 0 <= result["missed_pct"] <= 100
    assert result["breaks"] >= 0
    assert set(bench.measure(bench.Target("bird", line(20), kind="bird"), 11)) == {"alarmed", "alarms"}


def test_drone_midlatitude_east_and_north(tmp_path):
    # Synthetic diagonal. WGS84 at 45 degrees gives about 78.85 and 111.13 km per degree.
    (tmp_path / "parameters.csv").write_text("flight,route,speed,payload,altitude\n1,R1,6,0,50\n", encoding="ascii")
    with ZipFile(tmp_path / "flights.zip", "w") as archive:
        archive.writestr("flights/1.csv", "time,position_x,position_y,position_z\n" +
                         "".join(f"{t},{-75 + t * .00005},{45 + t * .00005},50\n" for t in range(21)))
    sample, = rt.drones(tmp_path)
    np.testing.assert_allclose(sample.wp[-1, 1:3], [78.85, 111.13], atol=.02)
    assert sample.speed_ratio == pytest.approx(1.1355, abs=.001)


def test_bird_streams_are_stable_across_drone_counts(monkeypatch):
    # Use the placement and noise draws, without running the tracker.
    bird = rt.Sample("bird", "a", "slow", line())
    drone = rt.Sample("M100", "b", "slow", line())
    monkeypatch.setattr(bench, "drone_triple", lambda wp, rng: {"recorded": bench.Target("drone", wp)})
    monkeypatch.setattr(bench, "bird_pair", lambda wp, rng, rejected: {"recorded": bench.Target(str(rng.random()), wp)})
    monkeypatch.setattr(bench, "measure", lambda target, seed: (target.name, seed))
    for count in (0, 26, 30):
        results, _, _ = bench.run(11, [drone] * count + [bird, bird])
        for offset in range(2):
            rng = np.random.default_rng([11, 26 + offset])
            assert results[count + offset]["recorded"] == (str(rng.random()), int(rng.integers(2**31)))
