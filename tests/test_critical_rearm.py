"""Повторна CRITICAL: трек, що вийшов за межу зони більш як на REARM_MARGIN_M, після повернення дзвонить знову."""
import math

import numpy as np
import pytest

from dronewatch.fusion.models import Sensor
from dronewatch.fusion.sim import default_sensors
from dronewatch.fusion.tracker import Track
from dronewatch.service.engine import Engine, Zone


class Clock:
    now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


class Still:
    """Рушій з одним треком, позицію якого тест задає напряму: перевіряємо правило тривог, а не трекер."""

    def __init__(self, zones, **kw):
        self.clock = Clock()
        self.eng = Engine(default_sensors(), zones, clock=self.clock, require_radar=False, min_age_s=0.0, **kw)
        self.track = Track.__new__(Track)
        self.track.id, self.track.state, self.track.confirmed_at, self.track.misses = 7, "CONFIRMED", 0.0, 0
        self.track.kinds = {"radar": 0.0, "rf": 0.0, "acoustic": 0.0}
        self.eng.tracker.tracks = [self.track]

    def at(self, x, y=0.0, misses=0):
        self.track.x, self.track.misses = np.array([x, y, 50.0, 0.0, 0.0, 0.0]), misses
        self.clock.now += 0.5
        return [a["level"] for a in self.eng._evaluate(self.clock.now - self.eng.t0)]


ZONES = [Zone("w", 2500, "WARNING"), Zone("c", 300, "CRITICAL")]


def test_rings_again_after_leaving_past_the_margin():
    s = Still(ZONES)
    assert s.at(200) == ["CRITICAL"]
    assert s.at(351) == []          # вихід сам не дзвонить, навіть у зоні WARNING
    assert s.at(299) == ["CRITICAL"]
    assert s.at(200) == []          # і далі знову один дзвінок на вхід


def test_jitter_on_the_edge_stays_silent():
    s = Still(ZONES)
    assert s.at(290) == ["CRITICAL"]
    for x in (310, 295, 349, 299, 350, 200):   # рівно 350 м ще не вихід
        assert s.at(x) == []


def test_no_new_warning_after_leaving_everything():
    s = Still(ZONES)
    assert s.at(2000) == ["WARNING"]
    assert s.at(200) == ["CRITICAL"]
    assert s.at(4000) == s.at(2000) == []
    assert s.at(200) == ["CRITICAL"]


def test_warning_alone_never_repeats():
    s = Still(ZONES)
    assert s.at(2000) == ["WARNING"]
    assert s.at(4000) == s.at(2000) == []


def test_must_leave_every_critical_zone():
    s = Still([Zone("a", 300, "CRITICAL"), Zone("b", 300, "CRITICAL", (500.0, 0.0))])
    assert s.at(0) == ["CRITICAL"]
    assert s.at(500) == []          # перейшов у сусідню критичну зону, не виходячи: як і раніше, без нового дзвінка
    assert s.at(840) == s.at(500) == []
    assert s.at(851) == []
    assert s.at(500) == ["CRITICAL"]


@pytest.mark.parametrize("misses", [1, 2, 3])
def test_exit_counts_on_any_missed_scan(misses):
    """Вихід зараховується й за самим прогнозом; дзвонити трек може, доки промахів не більше за max_coast."""
    s = Still(ZONES)
    assert s.at(200) == ["CRITICAL"]
    assert s.at(400, misses=misses) == []
    assert s.at(200, misses=misses) == (["CRITICAL"] if misses <= s.eng.max_coast else [])
    assert s.at(200) == (["CRITICAL"] if misses > s.eng.max_coast else [])


def test_distance_is_measured_in_both_axes_from_the_zone_centre():
    s = Still([Zone("c", 300, "CRITICAL", (100.0, 200.0))])
    assert s.at(100, 200) == ["CRITICAL"]
    assert s.at(100, 550) == s.at(100, 200) == []     # рівно 350 м по Y
    assert s.at(100, 551) == []
    assert s.at(100, 200) == ["CRITICAL"]


def test_standby_also_rearms_so_the_promoted_node_keeps_the_repeat():
    s = Still(ZONES, standby=True)
    assert not s.eng.active
    assert s.at(200) == ["CRITICAL"]
    assert s.at(400) == []
    assert s.at(200) == ["CRITICAL"]


def test_exit_counts_while_coasting_but_ring_waits_for_a_detection():
    s = Still(ZONES)
    assert s.at(200) == ["CRITICAL"]
    assert s.at(400, misses=9) == []
    assert s.at(200, misses=9) == []
    assert s.at(200) == ["CRITICAL"]


def test_position_that_is_not_a_number_does_not_count_as_an_exit():
    s = Still(ZONES)
    assert s.at(200) == ["CRITICAL"]
    assert s.at(math.nan) == s.at(200) == []


def test_repeat_is_a_new_incident_in_the_journal(tmp_path):
    s = Still(ZONES, db_path=str(tmp_path / "i.db"))
    for x in (200, 400, 200):
        s.track.x = np.array([x, 0.0, 50.0, 0.0, 0.0, 0.0])
        s.clock.now += 0.5
        alerts = s.eng._evaluate(s.clock.now - s.eng.t0)
        if alerts:
            s.eng.journal.record(alerts)
    rows = s.eng.db.execute("SELECT id, track_id, level FROM incidents ORDER BY id").fetchall()
    assert [tuple(r)[1:] for r in rows] == [(7, "CRITICAL"), (7, "CRITICAL")] and rows[0][0] != rows[1][0]


@pytest.mark.parametrize(("radius", "repeats"), [(400.0, True), (320.0, False)])
def test_whole_scan_with_a_radar_track(radius, repeats):
    """Через справжні ingest і tick: дрон виходить за межу 300 м до `radius` і вертається тим самим треком."""
    clock = Clock()
    radar = Sensor("radar1", "radar", (0, 0, 0), (3.0, math.radians(0.3), math.radians(0.3)), 1.0, 3000, 0.0, "radar")
    eng = Engine([radar], [Zone("c", 300, "CRITICAL")], clock=clock, min_age_s=0.0)
    path = [200 + i * 5 for i in range(int((radius - 200) / 5) + 1)]
    rings, ids = 0, set()
    for r in [200] * 10 + path + path[::-1] + [200] * 6:
        eng.ingest([{"sensor_id": "radar1", "ts": clock.now, "range_m": math.hypot(r, 60), "azimuth_deg": 90.0,
                     "elevation_deg": math.degrees(math.atan2(60, r))}])
        for a in eng.tick():
            rings += a["level"] == "CRITICAL"
            ids.add(a["track_id"])
        clock.now += 0.5
    eng.close()
    assert len(ids) == 1
    assert rings == (2 if repeats else 1)
