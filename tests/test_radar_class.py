import asyncio
import json
import random
from collections import Counter
from itertools import groupby
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi import FastAPI

from dronewatch.fusion.models import Sensor
from dronewatch.fusion.tracker import Tracker
from dronewatch.service import scanning
from dronewatch.service.app_runtime import Runtime
from dronewatch.service.catalog import UNKNOWN_MODEL
from dronewatch.service.engine import Engine, Zone
from dronewatch.service.evaluate import _Clock, read_events, simulate_recording, write_jsonl
from dronewatch.service.incident_routes import read_incidents
from dronewatch.service.radar_class import CLASSES, RadarHints


def replay(events, sensors, mode):
    rng = random.Random(42)
    clock = _Clock(events[0]["ts"])
    engine = Engine(sensors, [Zone("z", 5000, "CRITICAL")], clock=clock)
    frames = []
    hints = []
    try:
        for clock.now, batch in groupby(events, key=lambda e: e["ts"]):
            rows = list(batch)
            if mode:
                rows = [dict(e, target_class="bird" if mode == "bird" else rng.choice(sorted(CLASSES))) for e in rows]
            engine.ingest(rows)
            alarms = engine.tick()
            state = engine.state()
            for track in state["tracks"]:
                if "radar_hint" in track:
                    hints.append(track.pop("radar_hint"))
            frames.append((alarms, state))
        assert any(alerts for alerts, _ in frames)
        assert bool(hints) == bool(mode)
        if mode == "bird":
            assert all(h["class"] == "bird" for h in hints)
        return frames
    finally:
        engine.close()


@pytest.mark.parametrize("scenario", ["swarm", "maneuver", "none"])
def test_identical_alarms_and_tracks(scenario):
    events, _, sensors = simulate_recording(targets=scenario, duration=45, seed=7,
                                           birds_per_hour=600 if scenario == "none" else 0)
    baseline = replay(events, sensors, None)
    for mode in ("bird", "random"):
        actual = replay(events, sensors, mode)
        for (alerts, state), (expected, original) in zip(actual, baseline, strict=True):
            assert alerts == expected
            assert state == original


def radar(sid="r"):
    return Sensor(sid, "radar", (0, 0, 0), (5.0, 0.012, 0.026), 0.9, 1500, 0.0, "radar")


def event(t, value="bird", distance=300, sid="r"):
    return {"sensor_id": sid, "ts": t, "range_m": distance, "azimuth_deg": 0, "elevation_deg": 5, "target_class": value}


@pytest.fixture
def rig():
    clock = _Clock(1000)
    sensors = [radar(), radar("b"), radar("c")]
    sensors += [Sensor(k, "bearing", (0, 0, 0), (0.09,), 0.9, 1500, 0, k) for k in ("rf", "acoustic")]
    engine = Engine(sensors, [Zone("z", 1200, "CRITICAL")], clock=clock, min_age_s=0)
    yield engine, clock
    engine.close()


def step(engine, clock, *events):
    engine.ingest(events)
    engine.tick()
    clock.now += 0.5


def test_same_bearing_repeats_and_cleanup_without_rf(rig):
    engine, clock = rig
    for i in range(12):
        pair = [event(clock.now), event(clock.now, "drone", 900)]
        step(engine, clock, *(pair if i % 2 else pair[::-1]) * 3)
        if not i:
            assert len(engine.watch.radar.votes) == 2
            assert all(len(v["r"]) == 1 for v in engine.watch.radar.votes.values())
    tracks = sorted(engine.state()["tracks"], key=lambda tr: tr["y"])
    assert [tr["radar_hint"]["class"] for tr in tracks] == ["bird", "drone"]
    assert not engine.watch.idents
    engine.tracker.tracks.clear()
    step(engine, clock)
    assert not engine.watch.radar.votes


def test_noise_and_expiry(rig):
    engine, clock = rig
    step(engine, clock, event(clock.now), event(clock.now, "drone"))
    assert not engine.watch.radar.votes
    for value in ["bird"] * 9 + ["drone"]:
        step(engine, clock, event(clock.now, value))
    assert engine.state()["tracks"][0]["radar_hint"]["class"] == "bird"
    clock.now += 1.5
    assert "radar_hint" not in engine.state()["tracks"][0]
    engine.set_sensors([radar("other")])
    assert not engine.watch.radar.votes


def test_majority_cannot_hide_conflict(rig):
    engine, clock = rig
    for _ in range(12):
        step(engine, clock, event(clock.now), event(clock.now, sid="b"), event(clock.now, "drone", sid="c"))
    hint = engine.state()["tracks"][0]["radar_hint"]
    assert hint["conflict"] and hint["class"] is None
    assert [v["sensor_id"] for v in hint["sources"]] == ["b", "c", "r"]


@pytest.mark.parametrize("models", [["geran-2"], [UNKNOWN_MODEL], ["geran-2", "anafi-usa"]])
def test_rf_conflict(rig, models):
    engine, clock = rig
    for _ in range(12):
        step(engine, clock, event(clock.now))
    track, = engine.state()["tracks"]
    engine.watch.idents[track["id"]] = {str(i): Counter([v]) for i, v in enumerate(models)}
    current, = engine.state()["tracks"]
    assert current["identity_conflict"] == (len(models) > 1)
    assert current["radar_hint"]["conflict"]
    assert current["radar_hint"]["class"] == "bird"


@pytest.mark.parametrize("method", ["update", "snapshot"])
def test_hint_failure_does_not_break_scan(rig, method, monkeypatch, tmp_path, caplog):
    baseline, clock = rig
    for _ in range(12):
        step(baseline, clock, event(clock.now, None))
    clock.now = 1000
    path = str(tmp_path / "alerts.sqlite")
    engine = Engine([radar()], [Zone("z", 1200, "CRITICAL")], db_path=path, clock=clock, min_age_s=0)
    rt = Runtime(engine=engine)
    frames, indexed = [], []

    def fail(*args):
        raise RuntimeError("hint failed")

    async def record(rt, access, payload):
        frames.append(payload)

    monkeypatch.setattr(RadarHints, method, fail)
    monkeypatch.setattr(scanning, "broadcast", record)
    rt.ai = SimpleNamespace(indexer=SimpleNamespace(submit=lambda row, allowed: indexed.append(row)))
    app = FastAPI()
    try:
        for _ in range(12):
            engine.ingest([event(clock.now)])
            asyncio.run(scanning.scan_step(app, rt))
            clock.now += 0.5
        assert rt.scan.errors == engine.stats["scan_errors"] == 0
        assert caplog.messages.count("Radar hints unavailable") == 1
        assert len(frames) == 12
        track, = frames[-1]["tracks"]
        assert track["level"] == "CRITICAL" and "radar_hint" not in track
        assert frames[-1]["alerts"] == engine.alerts == baseline.alerts
        assert indexed == [{**a, "sensors": ",".join(a["sensors"])} for a in engine.alerts]
        assert len(indexed) == 1 and indexed[0]["level"] == "CRITICAL"
        assert read_incidents(path)[0]["track_id"] == track["id"]
    finally:
        engine.close()


def test_mqtt_bad_class_and_non_radar(rig):
    pytest.importorskip("paho.mqtt.client")
    from dronewatch.service.mqtt_in import MqttIngest
    engine, clock = rig
    mqtt = MqttIngest(engine, "localhost")
    values = ["bird", None, 1, [], {}, "x" * 10000, "unknown", "drone"]
    for sid in ("r", "rf", "acoustic"):
        rows = [event(clock.now, value, sid=sid) for value in values]
        mqtt._on_message(None, None, SimpleNamespace(topic="events/" + sid, payload=json.dumps(rows).encode()))
    assert len(engine.intake.buffer) == 3 * len(values)
    assert engine.intake.classes == {0: "bird", 7: "drone"}


def test_eval_jsonl_slow_radar_and_expiry(rig, tmp_path):
    engine, clock = rig
    engine.sensors["r"].period = 10
    path = tmp_path / "events.jsonl"
    write_jsonl(path, [event(clock.now), event(clock.now + 10)])
    for e in read_events(path):
        clock.now = e["ts"]
        step(engine, clock, e)
    hints = engine.watch.radar
    tid, = hints.votes
    assert hints.snapshot(tid, 29.99, False)["radar_hint"]["class"] == "bird"
    assert not hints.snapshot(tid, 30, False)


def test_dropped_measurement_does_not_shift_classes(rig, monkeypatch):
    engine, clock = rig
    engine.max_events_per_sensor = 1
    engine.ingest([event(clock.now)])
    engine.ingest([event(clock.now, "other"), event(clock.now, "drone", sid="b")])
    assert engine.intake.classes == {0: "bird", 1: "drone"}

    def broken(*args, **kwargs):
        raise RuntimeError("tracker failed")

    with monkeypatch.context() as patch:
        patch.setattr(engine.tracker, "step", broken)
        with pytest.raises(RuntimeError, match="tracker failed"):
            engine.tick()
    assert not engine.intake.classes
    step(engine, clock, event(clock.now, None))
    assert not engine.watch.radar.votes


def test_fast_pairs_preserve_input_indices_and_filter_state():
    sensor = radar()
    a, b = Tracker([sensor]), Tracker([radar()])

    def hit(distance):
        return "r", sensor.h(np.array([distance, 0, 60, 0, 0, 0], dtype=float))

    # Перший трек швидкий, другий отримує кілька відміток уже при народженні.
    for t, distances, ages, expected in [
        (0.0, [300, 900, 905], [0, 0.1, 0], [2, 1, 1]),
        (0.5, [920, 420, 925], [0.1, 0, 0], [1, 2, 1]),
    ]:
        dets = [hit(d) for d in distances]
        assignments = {}
        a.step(t, dets, ages=ages)
        b.step(t, dets, ages=ages, assignments=assignments)
        assert [assignments[i] for i in range(len(dets))] == expected
        for first, second in zip(a.tracks, b.tracks, strict=True):
            assert first.id == second.id
            np.testing.assert_array_equal(first.x, second.x)
            np.testing.assert_array_equal(first.P, second.P)
