"""Вертикальний промінь радара: ціль вище чи нижче променя радар не бачить, і правило «радар мусить бачити» це враховує."""
import math

import numpy as np
import pytest

from dronewatch.fusion.models import Sensor
from dronewatch.fusion.sim import Target, make_sensor, simulate
from dronewatch.fusion.tracker import Tracker
from dronewatch.service import config as cfgmod
from dronewatch.service.coverage import BLIND, GOOD, coverage


def radar(vfov_deg=20.0, tilt_deg=0.0, rng=3000.0):
    s = Sensor("r", "radar", (0, 0, 0), (5.0, math.radians(0.7), math.radians(1.5)), 0.9, rng, 0.0, "radar")
    s.vfov, s.tilt = math.radians(vfov_deg), math.radians(tilt_deg)
    return s


def test_point_above_the_beam_is_outside_and_tilt_brings_it_in():
    s = radar(20.0)
    assert s.in_vfov((1000, 0, 100))        # 5.7°: у промені ±10°
    assert not s.in_vfov((1000, 0, 200))    # 11.3°: вище
    assert not s.in_vfov((300, 0, 100))     # 18.4°: зблизька та сама висота вже над променем
    s.tilt = math.radians(10)
    assert s.in_vfov((300, 0, 100))


def test_unlimited_beam_sees_every_elevation():
    s = Sensor("r", "radar", (0, 0, 0), (5.0, 0.01, 0.02), 0.9, 1500, 0.0, "radar")
    assert s.in_vfov((10, 0, 1000)) and s.in_vfov((1000, 0, -50))


def test_real_radar_types_carry_their_vertical_coverage():
    assert math.degrees(make_sensor("robin-iris", "r", 0, 0).vfov) == pytest.approx(60)
    assert math.degrees(make_sensor("echodyne-echoguard", "r", 0, 0).vfov) == pytest.approx(80)
    assert math.degrees(make_sensor("blighter-a422", "r", 0, 0).vfov) == pytest.approx(20)
    assert math.degrees(make_sensor("radar-mid", "r", 0, 0).vfov) == pytest.approx(180)   # узагальнений: без обмеження
    assert math.degrees(make_sensor("blighter-a422", "r", 0, 0, tilt_deg=12).tilt) == pytest.approx(12)


def test_config_sets_vertical_beam_and_tilt():
    c = cfgmod.Config.model_validate({"sensors": [{"id": "r1", "type": "radar", "position": [0, 0], "max_range": 2000,
                                                   "vfov_deg": 20, "tilt_deg": 8}], "zones": []})
    s = cfgmod.build_sensors(c)[0]
    assert math.degrees(s.vfov) == pytest.approx(20) and math.degrees(s.tilt) == pytest.approx(8)


def test_simulated_radar_does_not_detect_a_target_above_its_beam():
    s = radar(20.0)
    s.clutter_rate = 0.0
    s.pd = 1.0
    over = Target("over", [(0, 200, 0, 150), (10, 200, 0, 150)])     # 36.9° над радаром
    far = Target("far", [(0, 1500, 0, 150), (10, 1500, 0, 150)])     # 5.7°
    hits = {"over": 0, "far": 0}
    for _, dets, truth in simulate([s], [over, far], duration=5.0, seed=1):
        for _, z in dets:
            name = min(truth, key=lambda n: abs(np.linalg.norm(truth[n][:2]) - z[0]))
            hits[name] += 1
    assert hits["over"] == 0 and hits["far"] > 0


def _overflight_sensors(pd_radar=0.95):
    r = make_sensor("blighter-a422", "radar1", 0, 0, heading_deg=270)   # дивиться на захід, звідки летить ціль; промінь 20°
    r.fov = 2 * np.pi
    r.pd, r.clutter_rate = pd_radar, 0.0
    rf = make_sensor("rf", "rf1", 400, -300)
    ac = make_sensor("acoustic", "ac1", -300, 200)
    for s in (rf, ac):
        s.clutter_rate = 0.0
    return [r, rf, ac]


def test_radar_confirmed_track_survives_flying_over_the_beam():
    """Дрон на 100 м іде над радар. Ближче ~570 м він вище променя (10°): радар мовчить. Висоту міряв радар, тож трекер
    знає, що ціль на краю чи поза променем, і не вбиває трек як хибний, поки його ведуть пеленги. Позиція над радаром
    грубша (лише перетин пеленгів), але це та сама ціль і той самий номер."""
    sensors = _overflight_sensors()
    target = Target("T", [(0, -1500, 0, 100), (130, 450, 0, 100)])   # 15 м/с на схід, над радаром у t=100
    tracker = Tracker(sensors)
    ident = None
    alive_over = []
    for t, dets, truth in simulate(sensors, [target], duration=125.0, seed=3):
        tracker.step(t, dets)
        if 50 <= t < 55 and ident is None:   # ще в промені: трек є і веде ціль точно
            near = [tr for tr in tracker.confirmed() if np.linalg.norm(tr.x[:2] - truth["T"][:2]) < 30]
            ident = near[0].id if near else None
        if 85 <= t <= 115:   # ціль у «конусі» над радаром
            same = [tr for tr in tracker.confirmed() if tr.id == ident]
            alive_over.append(bool(same) and np.linalg.norm(same[0].x[:2] - truth["T"][:2]) < 200)
    assert ident is not None
    assert np.mean(alive_over) > 0.95, "трек над радаром мав жити: радар цілі не бачить через геометрію, а не тому, що її немає"


def test_bearing_only_track_in_radar_cover_is_still_killed():
    """Fail-closed лишається: висоту треку з самих пеленгів не знаємо (припущення 60 ± 100 м), тож не можемо бути певні,
    що ціль поза променем, і радар зобовʼязаний її бачити. Радар, який мовчить (pd 0), робить такий трек хибним."""
    sensors = _overflight_sensors(pd_radar=0.0)
    target = Target("T", [(0, 300, 300, 60), (60, 300, 300, 60)])   # 1,7° над горизонтом радара на 424 м: у промені
    tracker = Tracker(sensors)
    late = []
    for t, dets, _ in simulate(sensors, [target], duration=60.0, seed=4):
        tracker.step(t, dets)
        if t > 20:
            late.append(len(tracker.confirmed()))
    assert max(late) == 0


def test_coverage_blind_cone_above_a_narrow_beam_and_tilt_shrinks_it():
    flat = coverage([make_sensor("blighter-a422", "r1", 0, 0)], target_alt=120.0)
    tilted = coverage([make_sensor("blighter-a422", "r1", 0, 0, tilt_deg=10)], target_alt=120.0)

    def cls(r, x, y):
        s = r["cell"]
        return next(c for a, b, c in r["cells"] if (a, b) == (int(x // s), int(y // s)))

    # у секторі 180° на північ; ціль на 120 м
    assert cls(flat, 0, 400) == BLIND      # 16,7°: над променем ±10°
    assert cls(flat, 0, 1100) == GOOD      # 6,2°
    assert cls(tilted, 0, 400) == GOOD     # промінь 0..20°
    assert flat["stats"]["blind"] > tilted["stats"]["blind"]


def test_floor_map_respects_the_lower_edge_of_a_tilted_beam():
    r = coverage([make_sensor("blighter-a422", "r1", 0, 0, tilt_deg=15)], floor=True)   # промінь 5..25°
    s = r["cell"]
    i = next(k for k, (a, b, _) in enumerate(r["cells"]) if (a, b) == (int(0 // s), int(300 // s)))
    rho = math.hypot((int(0 // s) + 0.5) * s, (int(300 // s) + 0.5) * s)
    assert r["floor"][i] == math.ceil(rho * math.tan(math.radians(5)) - 1e-6)


def test_emulator_skips_a_target_above_the_beam():
    from dronewatch.emulator import emulate
    s = {"id": "r1", "kind": "radar", "label": "radar", "pos": [0, 0], "max_range": 3000, "vfov_deg": 20, "tilt_deg": 0, "height": 0}
    assert emulate.in_vertical_beam(s, (1500, 0, 150)) and not emulate.in_vertical_beam(s, (300, 0, 150))
    assert emulate.in_vertical_beam({**s, "tilt_deg": 25}, (300, 0, 150))
    old = {k: v for k, v in s.items() if k not in ("vfov_deg", "tilt_deg")}   # старий сервіс без цих полів: як раніше
    assert emulate.in_vertical_beam(old, (10, 0, 1000))


def test_layout_and_config_api_carry_tilt():
    from dronewatch.service import layout
    lay = layout.Layout.model_validate({"sensors": [{"id": "R1", "type": "blighter-a422", "x": 0, "y": 0, "tilt": 12}]})
    s = layout.build(lay)[0]
    assert math.degrees(s.tilt) == pytest.approx(12) and math.degrees(s.vfov) == pytest.approx(20)
    cat = {t["id"]: t for t in layout.type_catalog()}
    assert cat["blighter-a422"]["vfov_deg"] == 20.0 and cat["radar-mid"]["vfov_deg"] == 180.0
