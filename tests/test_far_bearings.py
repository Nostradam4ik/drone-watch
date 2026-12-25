"""Ціль лише з пеленгів береться до дальності самих датчиків, без меншої сталої межі."""
import numpy as np
import pytest

from dronewatch.fusion.models import Sensor
from dronewatch.fusion.tracker import Tracker

SIGMA = np.radians(2.0)


def rf(name: str, x: float, max_range: float) -> Sensor:
    return Sensor(name, "bearing", (x, 0, 0), (SIGMA,), 0.7, max_range, 0.0, "rf")


def confirmed(distance: float, ranges: tuple[float, float] = (6000, 6000), scans: int = 12) -> list:
    """Дрон завис на півночі від двох датчиків (база 2 км), кожен скан дає два точні пеленги."""
    sensors = [rf("rf1", -1000, ranges[0]), rf("rf2", 1000, ranges[1])]
    tracker = Tracker(sensors)
    for i in range(scans):
        tracker.step(i * 0.5, [(s.name, np.array([np.arctan2(distance, -s.pos[0])])) for s in sensors])
    return tracker.confirmed()


@pytest.mark.parametrize("distance", [1500, 2200, 2600, 4000, 5800])
def test_target_is_taken_up_to_the_range_of_the_sensors(distance):
    tracks = confirmed(distance)
    assert len(tracks) == 1
    assert np.hypot(tracks[0].x[0], tracks[0].x[1] - distance) < 100


@pytest.mark.parametrize(("distance", "ranges"), [(6100, (6000, 6000)), (4000, (6000, 3000)), (4000, (3000, 6000)),
                                                  (1700, (1800, 1800))])
def test_crossing_beyond_either_sensor_is_not_a_target(distance, ranges):
    assert confirmed(distance, ranges) == []
