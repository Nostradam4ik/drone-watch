"""Демо: дрони не пролітають крізь будинки (lift_over_roofs) і DemoSource підіймає їх над дахами."""
import numpy as np
import pytest

from dronewatch.fusion.sim import Target, swarm_targets
from dronewatch.service.demo import DemoSource, lift_over_roofs, make_sensors
from test_occlusion import box_buildings

ROOF = box_buildings((100, -50, 200, 50, 60.0))   # дах 100 x 100 м на висоті 60 м
OVER = [(0, 0, 0, 40), (20, 300, 0, 40)]           # 15 м/с прямо над будинком на 40 м


def times(t: Target, step: float = 0.1) -> np.ndarray:
    return np.arange(t.wp[0, 0], t.wp[-1, 0], step)


def test_target_over_roof_stays_above_it():
    lifted = lift_over_roofs(Target("T", OVER), ROOF)
    for t in times(lifted):
        x, _, z = lifted.pos(t)
        if 100 <= x <= 200:
            assert z >= 62.0, (t, x, z)   # дах 60 + запас 5; на самому краю між відліками до 2 м менше (8 м/с * 0.25 с)


def test_climb_is_gradual():
    lifted = lift_over_roofs(Target("T", OVER), ROOF)
    t = np.arange(0, 20, 0.25)
    z = np.array([lifted.pos(s)[2] for s in t])
    assert np.max(np.abs(np.diff(z)) / 0.25) <= 8.0 + 1e-6


def test_target_away_from_buildings_is_unchanged():
    wp = [(0, 0, 500, 40), (20, 300, 500, 40)]
    lifted = lift_over_roofs(Target("T", wp), ROOF)
    for t in (0.0, 3.3, 10.0, 19.9):
        assert lifted.pos(t) == pytest.approx(Target("T", wp).pos(t))


def test_dive_over_roof_ends_on_the_roof():
    over = lift_over_roofs(Target("T", [(0, 0, 0, 40), (10, 150, 0, 40), (12, 150, 0, 0.0)]), ROOF)
    assert over.pos(12.0)[2] == pytest.approx(65.0)
    open_ground = lift_over_roofs(Target("T", [(0, 250, 400, 40), (10, 400, 400, 40), (12, 400, 400, 0.0)]), ROOF)
    assert open_ground.pos(12.0)[2] == pytest.approx(0.0)


def test_thin_building_between_samples_is_not_skipped():
    thin = box_buildings((150, -50, 152, 50, 30.0))   # 2 м завширшки: 20 м/с = 5 м за крок 0.25 с
    lifted = lift_over_roofs(Target("T", [(0, 0, 0, 10), (20, 400, 0, 10)]), thin)
    t_at_wall = 151.0 / 20.0
    assert lifted.pos(t_at_wall)[2] >= 35.0 - 2.0   # дах + запас, з поправкою на крок вибірки


def test_name_and_model_are_kept():
    lifted = lift_over_roofs(Target("S4", OVER, "anafi-usa"), ROOF)
    assert (lifted.name, lifted.model) == ("S4", "anafi-usa")


def test_demo_source_without_buildings_is_unchanged():
    src = DemoSource(make_sensors())
    for got, want in zip(src.targets, swarm_targets(models=True, dive=True), strict=True):
        assert np.array_equal(got.wp, want.wp)


BLOCK = box_buildings((-2000, -2000, 2000, 2000, 30.0))   # квартал на всю демо-ділянку


def lowest_truth(src: DemoSource) -> float:
    return min(float(p[2]) for _, _, truth in src.steps for p in truth.values())


def test_demo_source_with_buildings_keeps_all_truth_above_roofs():
    assert lowest_truth(DemoSource(make_sensors(), buildings=BLOCK)) >= 35.0 - 1e-6


def test_restart_and_set_sensors_keep_the_lift():
    src = DemoSource(make_sensors(), buildings=BLOCK)
    src.set_sensors(make_sensors())
    assert lowest_truth(src) >= 35.0 - 1e-6
