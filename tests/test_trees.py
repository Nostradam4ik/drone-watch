"""«А якщо дерева затуляють»: окремий, вимкнений за замовчуванням, гірший випадок для покриття. Висота дерев припущена."""
import numpy as np
import pytest
from fastapi.testclient import TestClient

from dronewatch.fusion.sim import make_sensor
from dronewatch.geo import LocalFrame
from dronewatch.service import config, occlusion
from dronewatch.service.app import app, build_runtime
from dronewatch.service.coverage import coverage
from dronewatch.service.dashboard_web import DashboardAccess
from dronewatch.service.occlusion import TREE_CLEAR_M, Buildings, LineOfSight, load_trees
from dronewatch.service.trees_build import TREE_SIZE_M, tile_trees
from test_occlusion import ORIGIN, WALL, _field, _varint, _zigzag, box_buildings

GROVE = (100.0, -50.0, 120.0, 50.0, 12.0)


def at(x, y):
    return np.array([float(x)]), np.array([float(y)])


def sees(los, sensor, x, y, alt) -> bool:
    return bool(los.visible(np.array(sensor, float), *at(x, y), alt)[0])


def floor_of(los, sensor, x, y) -> float:
    return float(los.min_visible_alt(np.array(sensor, float), *at(x, y))[0])


def test_trees_alone_block_a_low_target_and_set_a_floor():
    los = LineOfSight(trees=box_buildings(GROVE))
    assert not sees(los, (0, 0, 2), 200, 0, 15) and sees(los, (0, 0, 2), 200, 0, 30)
    # крона 12 м на 100..120 м, датчик 2 м, ціль за 200 м: 2 + (12 - 2) / 0,5 = 22 м
    assert floor_of(los, (0, 0, 2), 200, 0) == pytest.approx(22, abs=2)


def test_trees_add_to_buildings_and_the_taller_obstacle_wins():
    los = LineOfSight(box_buildings(WALL), trees=box_buildings((100, -50, 120, 50, 60)))
    assert floor_of(los, (0, 0, 2), 200, 0) == pytest.approx(118, abs=6)   # дерева 60 м вищі за стіну 40 м


def test_a_tree_right_next_to_the_sensor_does_not_blind_it():
    assert TREE_CLEAR_M == 10
    los = LineOfSight(trees=box_buildings((-4, -4, 4, 4, 12)))
    assert sees(los, (0, 0, 2), 200, 0, 5) and floor_of(los, (0, 0, 2), 200, 0) == 0.0


def test_a_sensor_inside_a_forest_is_still_blocked_by_it():
    """Не як із будинком: «власний» ліс не прозорий, прозоре лише місце впритул до датчика."""
    los = LineOfSight(trees=box_buildings((-100, -100, 150, 100, 12)))
    assert not sees(los, (0, 0, 2), 300, 0, 10)
    assert floor_of(los, (0, 0, 2), 300, 0) > 100


def test_coverage_says_whether_trees_were_counted_and_with_what_height():
    sensors = [make_sensor("radar-mid", "r1", 0, 0)]
    plain = coverage(sensors, los=LineOfSight(box_buildings(WALL)))
    assert plain["trees"] is False and plain["tree_height_m"] is None
    grove = box_buildings((100, -300, 120, 300, 12))
    grove.assumed_height = 12.0
    wooded = coverage(sensors, los=LineOfSight(trees=grove), floor=True)
    assert wooded["trees"] is True and wooded["tree_height_m"] == 12.0 and wooded["los"] is True
    assert max(f for f in wooded["floor"] if f is not None) > 15


# ---------- збирання файлу з карти ----------
def layer(name: str, features: list[tuple[int, str, list[int]]]) -> bytes:
    """features: (тип геометрії, kind, команди)."""
    out = _field(1, 2, name.encode()) + _field(5, 0, 4096) + _field(3, 2, b"kind")
    kinds = sorted({k for _, k, _ in features})
    for k in kinds:
        out += _field(4, 2, _field(1, 2, k.encode()))
    for gtype, kind, geom in features:
        feat = (_field(2, 2, _varint(0) + _varint(kinds.index(kind))) + _field(3, 0, gtype)
                + _field(4, 2, b"".join(_varint(g) for g in geom)))
        out += _field(2, 2, feat)
    return _field(3, 2, out)


def point(x: int, y: int) -> list[int]:
    return [1 | 1 << 3, _zigzag(x), _zigzag(y)]


def square(x: int, y: int, d: int) -> list[int]:
    return [*point(x, y), 2 | 3 << 3, _zigzag(d), 0, 0, _zigzag(d), _zigzag(-d), 0, 7 | 1 << 3]


def test_tile_reader_takes_tree_points_and_woods_but_not_scrub_or_street_lamps():
    tile = layer("pois", [(1, "tree", point(100, 200)), (1, "street_lamp", point(300, 300)),
                          (1, "tree", point(5000, 100))])   # за краєм тайла: це копія з сусіднього
    tile += layer("landuse", [(3, "forest", square(1000, 1000, 500)), (3, "wood", square(2000, 2000, 500)),
                              (3, "scrub", square(3000, 3000, 500)), (3, "park", square(100, 3000, 500))])
    rings = tile_trees(tile, 15, 16597, 11273)
    assert [kind for kind, _ in rings] == ["tree", "forest", "wood"]
    ring = rings[0][1]
    width_m = (ring[:, 0].max() - ring[:, 0].min()) * 111320 * np.cos(np.radians(ring[0, 1]))
    assert width_m == pytest.approx(TREE_SIZE_M, rel=0.02)


def write_trees(path, height_m=0.0, marker=True):
    frame = LocalFrame(ORIGIN)
    ring = np.array([frame.to_lonlat(x, y) for x, y in [(-2000, -2000), (2000, -2000), (2000, 2000), (-2000, 2000)]])   # ліс довкола всіх датчиків демо
    extra = {"trees": np.array([1])} if marker else {}
    np.savez(path, lonlat=ring, starts=np.array([0, 4]), height=np.full(1, height_m, np.float32),
             min_height=np.zeros(1, np.float32), **extra)


def test_loading_applies_the_configured_height_and_refuses_a_buildings_file(tmp_path):
    write_trees(tmp_path / "t.npz")
    trees = load_trees(tmp_path / "t.npz", ORIGIN, 18.0)
    assert isinstance(trees, Buildings) and trees.assumed_height == 18.0 and trees.height.tolist() == [18.0]
    write_trees(tmp_path / "b.npz", height_m=40.0, marker=False)
    with pytest.raises(ValueError, match="дерев"):
        load_trees(tmp_path / "b.npz", ORIGIN, 18.0)


# ---------- API ----------
def client_with(tmp_path, monkeypatch, trees_file: str) -> TestClient:
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    app.state.runtime = build_runtime(config.Config(mode="demo", origin=config.OriginCfg(lat=ORIGIN[0], lon=ORIGIN[1]),
                                                    map=config.MapCfg(buildings=str(tmp_path / "n.npz"), dem=str(tmp_path / "n2.npz"),
                                                                      trees=trees_file)))
    app.state.access = DashboardAccess()
    return TestClient(app)


def test_trees_are_off_unless_asked_for(tmp_path, monkeypatch):
    write_trees(tmp_path / "t.npz")
    client = client_with(tmp_path, monkeypatch, str(tmp_path / "t.npz"))
    plain = client.get("/api/coverage?floor=true").json()
    asked = client.get("/api/coverage?floor=true&trees=true").json()
    assert plain["trees"] is False and plain["los"] is False
    assert asked["trees"] is True and asked["tree_height_m"] == 12.0
    assert sum(f or 0 for f in asked["floor"]) > sum(f or 0 for f in plain["floor"])
    assert client.get("/api/coverage?floor=true").json() == plain   # прохання про дерева нічого не лишає по собі


@pytest.mark.parametrize("content", [None, b"not a trees file"], ids=["missing", "corrupt"])
def test_asking_for_trees_without_a_usable_file_says_so(tmp_path, monkeypatch, content):
    if content is not None:
        (tmp_path / "t.npz").write_bytes(content)
    client = client_with(tmp_path, monkeypatch, str(tmp_path / "t.npz"))
    r = client.get("/api/coverage?trees=true")
    assert r.status_code == 200 and r.json()["trees"] is False


def test_thousands_of_single_trees_are_stamped_at_once_with_the_same_result(tmp_path, monkeypatch):
    """Перевірка контуру для кожного з тисяч дерев тримала сервер десятки секунд: кожна дрібна операція numpy віддає GIL, і
    поряд із потоком дашборда його доводиться щоразу чекати. Квадрат дерева дає той самий піксель і без перевірки."""
    rng = np.random.default_rng(1)
    centres = rng.uniform(-600, 600, (2000, 2))
    h = TREE_SIZE_M / 2
    frame = LocalFrame(ORIGIN)
    rings = []
    for x, y in centres:
        rings += [list(frame.to_lonlat(x + dx, y + dy)) for dx, dy in [(-h, -h), (h, -h), (h, h), (-h, h)]]
    np.savez(tmp_path / "t.npz", lonlat=np.array(rings), starts=np.arange(0, 4 * len(centres) + 1, 4),
             height=np.zeros(len(centres), np.float32), min_height=np.zeros(len(centres), np.float32), trees=np.array([1]))
    trees = load_trees(tmp_path / "t.npz", ORIGIN, 12.0)
    one_by_one = Buildings(trees.xy, trees.starts, trees.height, trees.min_height)   # звичайний шлях, як у будинків
    box = (-600.0, -600.0, 600.0, 600.0)
    expected = one_by_one.window(box)[0]
    calls = []
    real = occlusion._inside
    monkeypatch.setattr(occlusion, "_inside", lambda *a: calls.append(1) or real(*a))
    got = trees.window(box)[0]
    assert (expected > 0).sum() > 1500 and np.array_equal(got, expected)
    assert not calls


@pytest.mark.parametrize("damage", ["empty", "header", "directory", "tile"])
def test_damaged_tree_map_reports_the_file_and_preserves_output(tmp_path, damage):
    pytest.importorskip("pmtiles")
    from pmtiles.tile import Compression, TileType
    from pmtiles.writer import Writer

    from dronewatch.service import trees_build

    path, out = tmp_path / "broken.pmtiles", tmp_path / "trees.npz"
    out.write_bytes(b"previous")
    if damage in ("empty", "header"):
        path.write_bytes(b"" if damage == "empty" else b"PMTiles")
    else:
        with path.open("wb") as stream:
            writer = Writer(stream)
            writer.write_tile(0, b"bad gzip")
            writer.finalize({"tile_type": TileType.MVT, "tile_compression": Compression.GZIP}, {})
        if damage == "directory":
            path.write_bytes(path.read_bytes()[:130])
    with pytest.raises(SystemExit, match=r"PMTiles.*broken\.pmtiles") as failure:
        trees_build.main(["--pmtiles", str(path), "--out", str(out)])
    if damage == "tile":
        assert "0/0/0" in str(failure.value)
    assert out.read_bytes() == b"previous"
