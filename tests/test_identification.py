"""Ідентифікація цілі: RF-датчик повідомляє модель дрона, сервіс привʼязує її до треку й сам вирішує, свій це чи ворог."""
import math
import random
from collections import Counter

import pytest

from dronewatch.fusion.models import Sensor
from dronewatch.service.catalog import DRONES, UNKNOWN_MODEL, describe
from dronewatch.service.engine import Engine, Zone
from dronewatch.service.ha import FencedError, NotActiveError
from dronewatch.service.rf_changes import INTERVAL_S, STALE_S, RFChange, RFHistory
from dronewatch.service.store import StoreError


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make_engine(clock):
    radar = Sensor("radar1", "radar", (0, 0, 0), (5.0, 0.012, 0.026), 0.9, 1500, 0.0, "radar")
    rf = Sensor("rf1", "bearing", (400, -300, 0), (0.09,), 0.7, 1800, 0.0, "rf")
    ac = Sensor("ac1", "bearing", (-300, 200, 0), (0.17,), 0.6, 700, 0.0, "acoustic")
    return Engine([radar, rf, ac], [Zone("z", 600, "WARNING")], clock=clock, min_age_s=0.0)


def bearing(sensor_pos, target):
    return math.degrees(math.atan2(target[0] - sensor_pos[0], target[1] - sensor_pos[1])) % 360.0


def events_for(clock, targets, rng, models, rf_label_sensor="rf1"):
    """Радар + RF (+ модель з RF) для кожної цілі; models[i] = ключ моделі або None."""
    out = []
    for target, model in zip(targets, models):
        r = math.hypot(*target[:2], target[2])
        out.append({"sensor_id": "radar1", "ts": clock.now, "range_m": r + rng.gauss(0, 3),
                    "azimuth_deg": bearing((0, 0), target) + rng.gauss(0, 0.4),
                    "elevation_deg": math.degrees(math.atan2(target[2], math.hypot(*target[:2])))})
        e = {"sensor_id": rf_label_sensor, "ts": clock.now, "azimuth_deg": bearing((400, -300), target) + rng.gauss(0, 1.0)}
        if model:
            e["drone_model"] = model
        out.append(e)
    return out


def run(models, starts, velocity, steps=14, extra=None):
    clock = Clock()
    eng = make_engine(clock)
    rng = random.Random(3)
    for i in range(steps):
        pos = [(x + velocity[0] * i * 0.5, y + velocity[1] * i * 0.5, z) for (x, y, z) in starts]
        eng.ingest(events_for(clock, pos, rng, models) + (extra(clock, pos) if extra else []))
        eng.tick()
        clock.now += 0.5
    return eng


def test_catalog_decides_side_not_the_sensor():
    assert describe("geran-2")["side"] == "enemy"
    assert describe("anafi-usa")["side"] == "friend"
    assert describe("dji-mavic-3")["side"] == "unknown"
    unknown = describe("something-new")
    assert unknown is not None and unknown["side"] == "unknown"
    assert describe(None) is None
    assert all(info["side"] in ("enemy", "friend", "unknown") for info in DRONES.values())
    assert all(info["shape"] in ("quad", "delta", "straight", "loiter") for info in DRONES.values())
    assert describe("geran-2")["shape"] == "delta" and describe("anafi-usa")["shape"] == "quad"


def test_rf_model_is_attached_to_the_track():
    eng = run(["geran-2"], [(-300, 500, 80)], (15, 0))
    tracks = eng.state()["tracks"]
    assert len(tracks) == 1
    assert tracks[0]["model"] == "geran-2" and tracks[0]["side"] == "enemy" and tracks[0]["identified_by"] == "rf"
    assert tracks[0]["model_name"].startswith("Герань") and tracks[0]["shape"] == "delta"


def test_no_rf_model_means_unknown_not_a_guess():
    eng = run([None], [(-300, 500, 80)], (15, 0))
    t = eng.state()["tracks"][0]
    assert t["model"] is None and t["side"] == "unknown" and t["identified_by"] is None


def test_model_from_non_rf_sensor_is_ignored():
    """Радар, що «знає» модель, підозрілий: ідентифікацію приймаємо лише від RF-датчика."""
    eng = run([None], [(-300, 500, 80)], (15, 0))
    r = eng.ingest([{"sensor_id": "radar1", "ts": eng.clock(), "range_m": 500.0, "azimuth_deg": 10.0,
                     "elevation_deg": 5.0, "drone_model": "anafi-usa"}])
    eng.tick()
    assert all(t["model"] is None for t in eng.state()["tracks"])
    assert r[0] == 1


def test_ambiguous_bearing_does_not_guess():
    """Два цілі на майже однаковому пеленгу від RF-датчика: чия модель, невідомо, тож ніхто її не отримує."""
    starts = [(100, 100, 80), (110, 112, 80)]
    eng = run(["geran-2", "anafi-usa"], starts, (0, 0), steps=6)
    models = [t["model"] for t in eng.state()["tracks"]]
    assert "anafi-usa" not in models or "geran-2" not in models


def test_oversized_model_key_is_rejected():
    clock = Clock()
    eng = make_engine(clock)
    eng.ingest([{"sensor_id": "rf1", "ts": clock.now, "azimuth_deg": 10.0, "drone_model": "x" * 500}])
    assert eng.intake.ident_buffer == []


def test_idents_are_dropped_with_the_track():
    eng = run(["geran-2"], [(-300, 500, 80)], (15, 0))
    assert eng.watch.idents
    eng.reset()
    assert not eng.watch.idents and not eng.intake.ident_buffer


# ---------- стійкість до підміни (security-review) ----------
def make_engine_two_rf(clock):
    sensors = [Sensor("radar1", "radar", (0, 0, 0), (5.0, 0.012, 0.026), 0.9, 1500, 0.0, "radar"),
               Sensor("rf1", "bearing", (400, -300, 0), (0.09,), 0.7, 1800, 0.0, "rf"),
               Sensor("rf2", "bearing", (-400, -300, 0), (0.09,), 0.7, 1800, 0.0, "rf")]
    return Engine(sensors, [Zone("z", 600, "WARNING")], clock=clock, min_age_s=0.0)


def feed(eng, clock, rf_models, steps=14, start=(-300, 500, 80), v=(15, 0)):
    """Радар + кожен RF-датчик: rf_models = {"rf1": "geran-2", "rf2": "anafi-usa"} (None = без моделі)."""
    rng = random.Random(5)
    for i in range(steps):
        pos = (start[0] + v[0] * i * 0.5, start[1] + v[1] * i * 0.5, start[2])
        ev = events_for(clock, [pos], rng, [None])
        for sid, model in rf_models.items():
            e = {"sensor_id": sid, "ts": clock.now, "azimuth_deg": bearing(eng.sensors[sid].pos[:2], pos) + rng.gauss(0, 1.0)}
            if model:
                e["drone_model"] = model
            ev.append(e)
        eng.ingest(ev)
        eng.tick()
        clock.now += 0.5


def test_disagreeing_rf_sensors_are_a_conflict_not_a_guess():
    clock = Clock()
    eng = make_engine_two_rf(clock)
    feed(eng, clock, {"rf1": "geran-2", "rf2": "anafi-usa"})   # один каже «ворог», інший «свій»
    t = eng.state()["tracks"][0]
    assert t["identity_conflict"] is True and t["side"] == "unknown" and t["model"] is None
    assert t["rf_change"] == {"previous": "unknown", "current": "conflict"}
    assert len(eng.audit.read()) == 1


def test_agreeing_rf_sensors_identify_the_track():
    clock = Clock()
    eng = make_engine_two_rf(clock)
    feed(eng, clock, {"rf1": "geran-2", "rf2": "geran-2"})
    t = eng.state()["tracks"][0]
    assert t["model"] == "geran-2" and t["side"] == "enemy" and t["identity_conflict"] is False


def test_unknown_model_keys_collapse_into_one_bucket():
    """Довільні ключі від датчика не мають роздувати памʼять: усе поза каталогом = одна «невідома модель»."""
    clock = Clock()
    eng = make_engine(clock)
    rng = random.Random(1)
    for i in range(14):
        pos = [(-300 + 15 * i * 0.5, 500, 80)]
        eng.ingest(events_for(clock, pos, rng, [f"fake-model-{i}"]))
        eng.tick()
        clock.now += 0.5
    keys = {k for per_sensor in eng.watch.idents.values() for votes in per_sensor.values() for k in votes}
    assert keys <= {"unknown"}, keys
    assert eng.state()["tracks"][0]["side"] == "unknown"


def test_one_vote_per_sensor_per_scan_so_a_burst_cannot_outvote():
    clock = Clock()
    eng = make_engine(clock)
    rng = random.Random(2)
    for i in range(12):   # чесна ідентифікація: по голосу за скан
        pos = [(-300 + 15 * i * 0.5, 500, 80)]
        eng.ingest(events_for(clock, pos, rng, ["geran-2"]))
        eng.tick()
        clock.now += 0.5
    pos = (-300 + 15 * 12 * 0.5, 500, 80)
    burst = [{"sensor_id": "rf1", "ts": clock.now, "azimuth_deg": bearing((400, -300), pos), "drone_model": "anafi-usa"}
             for _ in range(100)]   # потоп однієї підробленої моделі в одному скані
    eng.ingest(burst)
    eng.tick()
    assert eng.state()["tracks"][0]["model"] == "geran-2"


def test_ident_of_a_measurement_over_the_cap_is_not_counted():
    """Ідентифікація живе й гине разом зі своїм вимірюванням: відкинуте стелею не має впливати на треки."""
    clock = Clock()
    eng = make_engine(clock)
    eng.max_events_per_sensor = 3
    az = 90.0
    events = [{"sensor_id": "rf1", "ts": clock.now, "azimuth_deg": az + i * 0.01} for i in range(3)]
    events += [{"sensor_id": "rf1", "ts": clock.now, "azimuth_deg": az, "drone_model": "geran-2"} for _ in range(50)]
    eng.ingest(events)
    assert eng.intake.ident_buffer == []


# ---------- мітка «свій» не глушить тривогу (RF-ідентифікація не автентифікована) ----------
def test_friend_label_does_not_suppress_alert_or_journal_entry():
    friend = run(["anafi-usa"], [(-100, 100, 50)], (5, 0))
    t = friend.state()["tracks"][0]
    assert t["side"] == "friend" and t["level"] == "WARNING", "підміна RF-мітки не повинна ховати ціль у зоні"
    assert friend.alerts and friend.alerts[0]["side"] == "friend"
    assert friend.db.execute("SELECT side FROM incidents").fetchall() == [("friend",)]


def test_incident_journal_records_model_and_migrates_old_db(tmp_path):
    import sqlite3
    db = str(tmp_path / "old.db")
    with sqlite3.connect(db) as old:   # журнал старого формату без колонок моделі
        old.execute("CREATE TABLE incidents (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, track_id INTEGER, level TEXT, "
                    "zone TEXT, x REAL, y REAL, z REAL, speed REAL, sensors TEXT)")
        old.execute("INSERT INTO incidents (ts, track_id, level, zone, x, y, z, speed, sensors) VALUES (1,1,'WARNING','z',0,0,0,1,'radar')")
    clock = Clock()
    eng = Engine(make_engine(clock).sensors.values(), [Zone("z", 600, "WARNING")], clock=clock, min_age_s=0.0, db_path=db)
    rng = random.Random(3)
    for i in range(14):
        eng.ingest(events_for(clock, [(-100 + 2.5 * i, 100, 50)], rng, ["geran-2"]))
        eng.tick()
        clock.now += 0.5
    rows = eng.db.execute("SELECT model, model_name, side FROM incidents ORDER BY id").fetchall()
    assert rows[0] == (None, None, None)
    assert rows[-1][0] == "geran-2" and rows[-1][2] == "enemy" and rows[-1][1].startswith("Герань")
    assert eng.alerts[0]["model"] == "geran-2"


def run_late(models_by_step, steps=30, **engine_kwargs):
    """Дрон іде до радара (тривога піднімається рано); RF називає модель за розкладом: models_by_step(i) -> ключ або None."""
    clock = Clock()
    clock_eng = make_engine(clock)
    eng = Engine(clock_eng.sensors.values(), [Zone("z", 600, "WARNING")], clock=clock, min_age_s=0.0, **engine_kwargs)
    rng = random.Random(3)
    for i in range(steps):
        eng.ingest(events_for(clock, [(-500 + 40 * i, 100.0, 60.0)], rng, [models_by_step(i)]))
        eng.tick()
        clock.now += 0.5
    return eng


def test_a_model_named_after_the_alert_is_added_to_the_alert_and_the_journal():
    """Було: тривога, піднята до RF-ідентифікації, лишалась без моделі назавжди: і на екрані (після зникнення треку), і в журналі."""
    eng = run_late(lambda i: "geran-2" if i >= 12 else None)
    assert len(eng.alerts) == 1
    a = eng.alerts[0]
    assert a["model"] == "geran-2" and a["side"] == "enemy" and a["model_name"].startswith("Герань")
    assert eng.db.execute("SELECT model, model_name, side FROM incidents").fetchall() == [(a["model"], a["model_name"], "enemy")]


def test_a_model_already_in_the_alert_is_never_replaced_later():
    eng = run_late(lambda i: "geran-2" if i < 8 else "anafi-usa")
    assert eng.alerts[0]["model"] == "geran-2"
    assert eng.db.execute("SELECT model, side FROM incidents").fetchall() == [("geran-2", "enemy")]


def test_an_unidentified_target_leaves_the_alert_without_a_model():
    eng = run_late(lambda i: None)
    assert eng.alerts[0]["model"] is None
    assert eng.db.execute("SELECT model, model_name, side FROM incidents").fetchall() == [(None, None, "unknown")]


def test_a_review_by_the_operator_survives_the_model_being_added():
    eng = run_late(lambda i: "geran-2" if i >= 12 else None, steps=8)   # тривога є, моделі ще нема
    eng.review_incident(eng.alerts[0]["id"], "confirmed", "operator", "бачу")
    rng = random.Random(4)
    for i in range(8, 30):
        eng.ingest(events_for(eng.clock, [(-500 + 40 * i, 100.0, 60.0)], rng, ["geran-2"]))
        eng.tick()
        eng.clock.now += 0.5
    row = eng.db.execute("SELECT model, status, reviewed_by, review_note FROM incidents").fetchall()
    assert row == [("geran-2", "confirmed", "operator", "бачу")]


def test_rf_change_requires_fresh_votes_and_elapsed_time():
    history = RFHistory()
    for t, model in enumerate("AAABABBA"):
        assert history.observe(7, t, {model}) is None
    for t in (8, 8.1, 8.2):
        assert history.observe(7, t, {"B"}) is None
    assert history.observe(7, 9, set()) is None
    event = history.observe(7, 10, {"B"})
    assert event and (event.previous, event.current) == ("A", "B")
    assert history.snapshot(12)["rf_change"] is None
    event.committed.set()
    assert history.snapshot(12)["rf_change"] == {"previous": "A", "current": "B"}
    for t in range(13, 60):
        assert history.observe(7, t, {"B"}) is None


def test_rf_vote_every_other_scan_counts_only_fresh_votes():
    history = RFHistory()
    for i in range(10):
        votes = set() if i % 2 else {"A" if i < 6 else "B"}
        assert history.observe(7, i * 0.5, votes) is None
        assert history.count == i // 2 % 3 + 1
    change = history.observe(7, 5.0, {"B"})
    assert change and (change.previous, change.current) == ("A", "B")


@pytest.mark.parametrize("empty_scan", [False, True])
def test_rf_stale_gap_restarts_candidate_even_without_intervening_scans(empty_scan):
    history = RFHistory(stable="A")
    assert history.observe(7, 0, {"B"}) is None
    assert history.observe(7, 1, {"B"}) is None
    if empty_scan:
        assert history.observe(7, 1 + STALE_S, set()) is None
        assert history.candidate is None and history.count == 0
    resumed = 1.5 + STALE_S
    assert history.observe(7, resumed, {"B"}) is None
    assert history.observe(7, resumed + 1, {"B"}) is None
    assert history.observe(7, resumed + 2, {"B"}) is not None


def test_rf_orphan_expires_and_late_writer_cannot_duplicate_change():
    history = RFHistory(stable="A")
    changes = []
    for t in range(int(INTERVAL_S) + 3):
        change = history.observe(7, t, {"B"})
        if change:
            changes.append(change)
    old, retry = changes
    assert old.failed.is_set()
    eng = make_engine(Clock())
    with eng.journal.db_lock:
        eng.journal.record_rf_changes(changes)
    assert retry.committed.is_set() and not old.committed.is_set()
    assert len(eng.audit.read()) == 1


def test_rf_timeout_does_not_cancel_in_progress_audit():
    history = RFHistory(stable="A")
    for t in range(3):
        change = history.observe(7, t, {"B"})
    assert change and change.claim()
    for t in range(3, int(INTERVAL_S) + 5):
        assert history.observe(7, t, {"B"}) is None
    assert not change.failed.is_set()
    change.committed.set()
    assert history.latest() is change


@pytest.mark.parametrize("error", [NotActiveError(), FencedError("lease", stored=2), StoreError("offline")])
def test_rf_fence_failure_does_not_escape_to_writer(monkeypatch, error):
    eng = make_engine(Clock())

    def unavailable():
        raise error

    monkeypatch.setattr(eng.journal, "fence", unavailable)
    change = RFChange(7, "A", "B")
    with eng.journal.db_lock:
        eng.journal.record_rf_changes([change])
    assert not change.committed.is_set() and eng.audit.read() == []


def test_rf_jumping_target_limits_changes_per_track():
    history = RFHistory()
    times = []
    for t in range(100):
        change = history.observe(1, t, {"AB"[(t // 3) % 2]})
        if change:
            times.append(t)
            change.committed.set()
    assert times == [5, 38, 71]


def test_rf_conflict_needs_simultaneous_votes_and_is_logged_once():
    history = RFHistory()
    events = []
    for t in range(50):
        change = history.observe(1, t, {"A"} if t < 3 else {"A", "B"})
        if change:
            events.append((change.previous, change.current))
            change.committed.set()
    assert events == [("A", "conflict")]


def test_rf_loss_is_quiet_and_does_not_change_alarm():
    eng = run_late(lambda i: "geran-2" if i < 10 else None, steps=18)
    track = eng.state()["tracks"][0]
    assert track["rf_stale"] and track["rf_change"] is None
    assert eng.audit.read() == []
    assert len(eng.alerts) == 1 and eng.alerts[0]["level"] == "WARNING"


def test_rf_change_committed_once_without_replacing_alarm():
    eng = run_late(lambda i: "geran-2" if i < 8 else "anafi-usa", steps=18)
    track = eng.state()["tracks"][0]
    assert track["rf_change"] == {"previous": "geran-2", "current": "anafi-usa",
                                  "previous_name": DRONES["geran-2"]["name"], "current_name": DRONES["anafi-usa"]["name"]}
    rows = eng.audit.read()
    assert len(rows) == 1 and rows[0]["action"] == "rf_model_change"
    assert rows[0]["target"] == f"track={track['id']} geran-2 -> anafi-usa"
    assert eng.audit.verify().ok
    assert len(eng.alerts) == 1 and eng.alerts[0]["level"] == "WARNING"
    assert eng.alerts[0]["model"] == "geran-2"
    eng.reset()
    assert not eng.watch.rf


def test_failed_rf_audit_keeps_alarm_and_hides_event(monkeypatch):
    from dronewatch.service.audit import AuditLog

    def fail(self, entry):
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(AuditLog, "append_locked", fail)
    eng = run_late(lambda i: "geran-2" if i < 8 else "anafi-usa", steps=18)
    assert eng.state()["tracks"][0]["rf_change"] is None
    assert eng.audit.read() == []
    assert len(eng.alerts) == 1 and eng.alerts[0]["level"] == "WARNING"


# ---------- rf_current: про що RF згоден просто зараз, незалежно від журналу змін ----------
def two_sensors(steps):
    """steps: пари (модель rf1, модель rf2) по сканах через 0,5 с. Повертає стан цілі після кожного скану, зміни записано одразу."""
    eng = make_engine(Clock())
    eng.watch.rf[1], eng.watch.idents[1] = RFHistory(), {}
    out = []
    for k, votes in enumerate(steps):
        t = k * 0.5
        for sid, model in zip(("rf1", "rf2"), votes):
            eng.watch.idents[1].setdefault(sid, Counter())[model] += 1
        change = eng.watch.rf[1].observe(1, t, set(votes))
        if change:
            change.committed.set()
        out.append({**eng.watch.identity(1), **eng.watch.rf[1].snapshot(t)})
    return out


def test_a_fresh_conflict_is_visible_while_the_change_log_is_rate_limited():
    friend, enemy = "leleka-100", "geran-2"
    states = two_sensors([(enemy, enemy)] * 3 + [(friend, friend)] * 20 + [(friend, enemy)] * 10)
    before, first, last = states[22], states[23], states[-1]
    assert before["side"] == "friend" and before["rf_current"] == friend
    # саме те, що бачив оператор: голоси й журнал ще кажуть «свій»
    assert last["side"] == "friend" and not last["identity_conflict"] and not last["rf_stale"]
    assert last["rf_change"]["current"] == friend
    assert first["rf_current"] is None            # перша ж суперечка знімає згоду
    assert last["rf_current"] == "conflict"


def test_current_agreement_needs_steady_fresh_votes():
    history = RFHistory()
    seen = []
    for t in range(4):
        history.observe(1, t, {"A"})
        seen.append(history.snapshot(t)["rf_current"])
    assert seen == [None, None, "A", "A"]
    history.observe(1, 4, {"B"})
    assert history.snapshot(4)["rf_current"] is None
    for t in (5, 6, 7):
        history.observe(1, t, {"A"})
    assert history.snapshot(7)["rf_current"] == "A"
    assert history.snapshot(7 + STALE_S)["rf_current"] is None
    for t in range(20, 30):   # датчики чергуються й кажуть різне
        history.observe(1, t, {"A"} if t % 2 else {"B"})
        assert history.snapshot(t)["rf_current"] is None


def test_an_unknown_model_beside_a_known_one_is_not_agreement():
    history = RFHistory()
    for t in range(5):
        history.observe(1, t, {"A"})
    history.observe(1, 5, {"A", UNKNOWN_MODEL})
    assert history.snapshot(5)["rf_current"] is None
    history.observe(1, 6, {"A"})
    assert history.snapshot(6)["rf_current"] is None
    history.observe(1, 5 + STALE_S, {"A"})
    assert history.snapshot(5 + STALE_S)["rf_current"] == "A"


def test_one_sensor_naming_two_models_for_a_target_is_not_agreement():
    """Такий датчик голосу не має, але й згодою це не є: під тим самим пеленгом може бути друга ціль."""
    eng = run_late(lambda i: "leleka-100")
    tr, rf = eng.tracker.tracks[0], eng.sensors["rf1"]
    t, az = eng.watch.rf[tr.id].last_seen + 0.5, math.atan2(tr.x[1] - rf.pos[1], tr.x[0] - rf.pos[0])
    eng.watch.assign_idents([("rf1", az, "leleka-100")], eng.tracker.tracks, eng.sensors, t)
    assert eng.watch.rf[tr.id].snapshot(t)["rf_current"] == "leleka-100"
    eng.watch.assign_idents([("rf1", az, "leleka-100"), ("rf1", az, "geran-2")], eng.tracker.tracks, eng.sensors, t + 0.5)
    assert eng.watch.rf[tr.id].snapshot(t + 0.5)["rf_current"] is None


def test_two_models_in_the_very_first_rf_scan_are_remembered_and_forgotten_with_the_track():
    eng = run_late(lambda i: None)
    tr, rf = eng.tracker.tracks[0], eng.sensors["rf1"]
    az = math.atan2(tr.x[1] - rf.pos[1], tr.x[0] - rf.pos[0])
    assert not eng.watch.rf
    for i in range(8):
        found = [("rf1", az, "leleka-100")] + ([("rf1", az, "geran-2")] if i == 0 else [])
        eng.watch.assign_idents(found, eng.tracker.tracks, eng.sensors, i * 0.5)
        if i == 0:
            assert eng.watch.identity(tr.id)["model"] is None   # голосу з цього нема
        assert eng.watch.rf[tr.id].current(i * 0.5) == ("leleka-100" if i * 0.5 >= STALE_S else None)
    eng.watch.idents.clear()   # трек, що мав лише неоднозначні скани
    eng.watch.forget_idents(set())
    assert not eng.watch.rf
