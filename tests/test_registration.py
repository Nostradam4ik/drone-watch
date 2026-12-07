"""Реєстрація датчиків за еталонним польотом: позиція, азимут, дальність, кут місця й годинник разом; чесно про невизначуване."""
import json
import math

import numpy as np
import pytest
import yaml

from dronewatch.fusion.registration import Path3D, register
from dronewatch.service import calibrate

SOUND = 343.0


def flight(radii=(250.0, 450.0), speed=15.0, both_ways=True, centre=(0.0, 0.0)) -> np.ndarray:
    """(t, x, y, z): кола різного радіуса, друге в зворотний бік, з різною висотою."""
    rows, t = [], 0.0
    for k, r in enumerate(radii):
        sign = -1.0 if both_ways and k % 2 else 1.0
        n = int(2 * math.pi * r / speed)
        for i in range(n):
            a = sign * speed * i / r
            rows.append((t, centre[0] + r * math.cos(a), centre[1] + r * math.sin(a), 60.0 + 50.0 * k))
            t += 1.0
    return np.array(rows)


def measure(rows, pos, *, kind="radar", sigma=(3.0, 0.6, 1.0), range_bias=0.0, az_bias=0.0, el_bias=0.0, clock=0.0, latency=0.0,
            sound=False, clutter=0.0, seed=1):
    """Події датчика в справжній точці pos: ts = момент вимірювання + latency + clock."""
    rng = np.random.default_rng(seed)
    path = Path3D(rows)
    ts, zs = [], []
    for t in np.arange(rows[0, 0] + 3.0, rows[-1, 0] - 3.0, 0.5):
        arrive = t - latency - clock
        emit = arrive
        if sound:
            for _ in range(8):
                emit = arrive - float(np.linalg.norm(path(np.array([emit]))[0][0] - pos)) / SOUND
        d = path(np.array([emit]))[0][0] - pos
        az = math.degrees(math.atan2(d[0], d[1])) + az_bias + sigma[1] * rng.normal()
        if kind == "radar":
            el = math.degrees(math.atan2(d[2], math.hypot(d[0], d[1]))) + el_bias + sigma[2] * rng.normal()
            zs.append((float(np.linalg.norm(d)) + range_bias + sigma[0] * rng.normal(), az % 360, el))
        else:
            zs.append((az % 360,))
        ts.append(t)
        if rng.random() < clutter:   # хибна відмітка в той самий момент
            ts.append(t)
            zs.append((rng.uniform(50, 1000), rng.uniform(0, 360), rng.uniform(0, 30)) if kind == "radar" else (rng.uniform(0, 360),))
    return np.array(ts), np.array(zs)


def test_radar_recovers_position_angles_range_and_clock_together_despite_clutter():
    rows = flight()
    true = np.array([6.0, -4.0, 3.0])
    ts, zs = measure(rows, true, range_bias=8.0, az_bias=2.5, el_bias=-1.0, clock=0.4, latency=0.1, clutter=0.5)
    r = register("radar", (0.0, 0.0, 3.0), ts, zs, Path3D(rows), sigma=(3.0, 0.6, 1.0), latency_s=0.1)
    assert r.value["east_m"] == pytest.approx(6.0, abs=1.0) and r.value["north_m"] == pytest.approx(-4.0, abs=1.0)
    assert r.value["range_bias_m"] == pytest.approx(8.0, abs=0.8)
    assert r.value["azimuth_bias_deg"] == pytest.approx(2.5, abs=0.2)
    assert r.value["elevation_bias_deg"] == pytest.approx(-1.0, abs=0.2)
    assert r.value["clock_s"] == pytest.approx(0.4, abs=0.07)
    assert all(r.determined.values())
    assert r.rms_after["azimuth_deg"] < 0.7 < r.rms_before["azimuth_deg"]
    assert r.used > 0.9 * (len(ts) / 1.5)


def test_microphone_position_heading_and_clock_with_the_travel_time_of_sound():
    rows = flight(radii=(120.0, 300.0))
    true = np.array([-40.0, 25.0, 0.0])
    ts, zs = measure(rows, true, kind="bearing", sigma=(0.0, 4.0), az_bias=-5.0, clock=0.3, sound=True)
    r = register("bearing", (-46.0, 30.0, 0.0), ts, zs, Path3D(rows), sigma=(4.0,), prop_speed=SOUND)
    assert r.value["east_m"] == pytest.approx(6.0, abs=3.0) and r.value["north_m"] == pytest.approx(-5.0, abs=3.0)
    assert r.value["azimuth_bias_deg"] == pytest.approx(-5.0, abs=0.7)
    assert r.value["clock_s"] == pytest.approx(0.3, abs=0.15)
    assert "range_bias_m" not in r.value


def test_one_circle_around_the_sensor_cannot_separate_clock_from_azimuth():
    """Колом в один бік навколо самого датчика запізнення годинника виглядає точнісінько як поворот датчика."""
    rows = flight(radii=(300.0,))
    ts, zs = measure(rows, np.zeros(3), kind="bearing", sigma=(0.0, 1.0), az_bias=2.0, clock=0.4)
    r = register("bearing", (0.0, 0.0, 0.0), ts, zs, Path3D(rows), sigma=(1.0,))
    assert not r.determined["clock_s"] and not r.determined["azimuth_bias_deg"]


def test_refuses_when_there_are_too_few_matching_measurements():
    rows = flight()
    ts, zs = measure(rows, np.zeros(3))
    with pytest.raises(ValueError, match="замало"):
        register("radar", (0.0, 0.0, 0.0), ts[:10], zs[:10], Path3D(rows), sigma=(3.0, 0.6, 1.0))
    with pytest.raises(ValueError, match="замало"):   # еталон з іншого часу
        register("radar", (0.0, 0.0, 0.0), ts + 1e6, zs, Path3D(rows), sigma=(3.0, 0.6, 1.0))


def test_path_does_not_invent_positions_in_gaps():
    rows = np.array([(0.0, 0, 0, 0), (1.0, 10, 0, 0), (20.0, 200, 0, 0), (21.0, 210, 0, 0)], float)
    pos, ok = Path3D(rows, max_gap_s=5.0)(np.array([-1.0, 0.5, 10.0, 20.5, 22.0]))
    assert list(ok) == [False, True, False, True, False]
    assert pos[1] == pytest.approx([5, 0, 0])


CONFIG = {
    "origin": {"lat": 48.8865, "lon": 2.3408},
    "auth": {"mode": "disabled"}, "dashboard": {"auth": "disabled"},
    "sensors": [
        {"id": "radar1", "type": "radar", "position": [0, 0], "max_range": 1500, "noise": {"range_m": 3, "azimuth_deg": 0.6,
                                                                                         "elevation_deg": 1.0}},
        {"id": "rf1", "type": "rf", "position": [400, -300], "max_range": 1800, "noise": {"azimuth_deg": 3}},
        {"id": "quiet", "type": "rf", "position": [0, 100], "max_range": 1800, "noise": {"azimuth_deg": 3}},
    ],
    "zones": [{"name": "A", "radius_m": 300, "level": "CRITICAL"}],
}


def test_command_reports_corrections_and_a_config_fragment(tmp_path, capsys):
    rows = flight()
    ts, zs = measure(rows, np.array([5.0, 3.0, 0.0]), range_bias=6.0, az_bias=1.5)
    bt, bz = measure(rows, np.array([400.0, -300.0, 0.0]), kind="bearing", sigma=(0.0, 3.0), az_bias=4.0, seed=2)
    events = [{"sensor_id": "radar1", "ts": t, "range_m": z[0], "azimuth_deg": z[1], "elevation_deg": z[2]} for t, z in zip(ts, zs)]
    events += [{"sensor_id": "rf1", "ts": t, "azimuth_deg": z[0]} for t, z in zip(bt, bz)]
    events += [{"sensor_id": "radar1", "ts": 1.0, "heartbeat": True}]
    (tmp_path / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    (tmp_path / "gps.jsonl").write_text(
        "".join(json.dumps({"t": t, "id": "gps1", "x": x, "y": y, "z": z}) + "\n" for t, x, y, z in rows), encoding="utf-8")
    (tmp_path / "cfg.yaml").write_text(yaml.safe_dump(CONFIG), encoding="utf-8")
    before = (tmp_path / "cfg.yaml").read_bytes()
    argv = ["--events", str(tmp_path / "events.jsonl"), "--truth", str(tmp_path / "gps.jsonl"), "--config", str(tmp_path / "cfg.yaml"),
            "--json", str(tmp_path / "out.json")]
    assert calibrate.main(argv) == 0
    out = capsys.readouterr().out
    report = json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))
    radar = report["radar1"]["suggested"]
    assert radar["position"] == pytest.approx([5.0, 3.0], abs=1.0)
    assert radar["bias"]["range_m"] == pytest.approx(6.0, abs=0.8) and radar["bias"]["azimuth_deg"] == pytest.approx(1.5, abs=0.2)
    assert report["rf1"]["suggested"]["bias"]["azimuth_deg"] == pytest.approx(4.0, abs=0.8)
    assert "error" in report["quiet"] and "quiet" in out
    assert (tmp_path / "cfg.yaml").read_bytes() == before   # конфіг людина змінює сама


def test_command_rejects_a_truth_file_with_several_targets(tmp_path, capsys):
    (tmp_path / "events.jsonl").write_text('{"sensor_id": "radar1", "ts": 1, "heartbeat": true}\n', encoding="utf-8")
    (tmp_path / "gps.jsonl").write_text('{"t": 1, "id": "a", "x": 0, "y": 0}\n{"t": 1, "id": "b", "x": 0, "y": 0}\n',
                                        encoding="utf-8")
    (tmp_path / "cfg.yaml").write_text(yaml.safe_dump(CONFIG), encoding="utf-8")
    assert calibrate.main(["--events", str(tmp_path / "events.jsonl"), "--truth", str(tmp_path / "gps.jsonl"),
                           "--config", str(tmp_path / "cfg.yaml")]) == 2
    assert "--id" in capsys.readouterr().err


def test_position_uncertainty_never_claims_better_than_the_gps_itself():
    """Сталий зсув GNSS з даних не видно: він цілком переходить у позицію датчика, тож σ позиції не буває меншою за нього."""
    rows = flight()
    ts, zs = measure(rows, np.zeros(3))
    r = register("radar", (0.0, 0.0, 0.0), ts, zs, Path3D(rows), sigma=(3.0, 0.6, 1.0))
    assert 2.0 <= r.std["east_m"] < 2.5 and 2.0 <= r.std["north_m"] < 2.5 and r.determined["east_m"]
    worse = register("radar", (0.0, 0.0, 0.0), ts, zs, Path3D(rows), sigma=(3.0, 0.6, 1.0), gps_m=5.0)
    assert worse.std["east_m"] >= 5.0 and not worse.determined["east_m"]
