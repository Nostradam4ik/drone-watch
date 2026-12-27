"""Запис і відтворення інцидентів: знімок до тривоги, дописування після неї, межі, збій запису не ламає трекінг, API."""
import sqlite3
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from dronewatch.fusion.sim import default_sensors
from dronewatch.service import app, config
from dronewatch.service.engine import Engine, Zone
from dronewatch.service.replay import PURGE_BATCH, ReplayOptions, ReplayRecorder, read_replay
from helpers_auth import login_as
from test_dashboard import FAST  # noqa: F401  (щоб fixture-імпорти збігались з іншими API-тестами)
from test_review import _real_alert_engine

OPTS = ReplayOptions(before_s=5.0, after_s=3.0, step_s=1.0, retention_days=30)


def alert(i=1, ts=10.0):
    return {"id": i, "ts": ts}


def rec(tmp_path, opts=OPTS):
    db = sqlite3.connect(str(tmp_path / "r.db"))
    db.execute("CREATE TABLE incidents (id INTEGER PRIMARY KEY)")
    return ReplayRecorder(db, opts), str(tmp_path / "r.db")


def frame(n):
    return lambda: [[n, 1.0, 2.0, 3.0, 0.5, 0.5, 1, "e", 0]]


SETUP = lambda: {"sensors": [], "zones": [], "origin": {"lat": 1, "lon": 2}}  # noqa: E731


def test_nothing_is_written_without_an_alert(tmp_path):
    r, _ = rec(tmp_path)
    for t in range(30):
        r.on_scan(float(t), frame(1), [], SETUP)
    assert r.db.execute("SELECT count(*) FROM incident_replays").fetchone() == (0,)
    assert len(r._ring) <= 6   # кільце не росте безмежно: лише before_s


def test_snapshot_has_pre_window_and_is_completed_after(tmp_path):
    r, path = rec(tmp_path)
    for t in range(10):
        r.on_scan(float(t), frame(t), [], SETUP)
    r.on_scan(10.0, frame(10), [alert(1, 10.0)], SETUP)
    early = read_replay(path, 1)
    assert early["complete"] is False
    assert [f[0] for f in early["frames"]] == [-5.0, -4.0, -3.0, -2.0, -1.0, 0.0]   # лише before_s, з кадром самої тривоги
    for t in (11, 12, 13, 14):
        r.on_scan(float(t), frame(t), [], SETUP)
    done = read_replay(path, 1)
    assert done["complete"] is True
    assert [f[0] for f in done["frames"]][-1] == 3.0   # after_s = 3 с, далі не пишемо
    assert done["frames"][0][1][0][0] == 5   # кадр t=5: перший у вікні


def test_alert_between_steps_still_gets_its_own_frame(tmp_path):
    r, path = rec(tmp_path)
    r.on_scan(0.0, frame(0), [], SETUP)
    r.on_scan(0.4, frame(7), [alert(2, 0.4)], SETUP)   # крок ще не минув
    f = read_replay(path, 2)["frames"]
    assert f[-1] == [0.0, [[7, 1.0, 2.0, 3.0, 0.5, 0.5, 1, "e", 0]]]


def test_two_alerts_are_independent_and_flush_completes_pending(tmp_path):
    r, path = rec(tmp_path)
    r.on_scan(1.0, frame(1), [alert(1, 1.0), alert(2, 1.0)], SETUP)
    r.flush()
    assert read_replay(path, 1)["complete"] and read_replay(path, 2)["complete"]
    assert r._pending == {} and not r._ring


def test_frame_cap_and_retention(tmp_path):
    r, path = rec(tmp_path, ReplayOptions(before_s=1.0, after_s=1.0, step_s=1.0, retention_days=1))
    r.on_scan(0.0, frame(1), [alert(1, 0.0)], SETUP)
    r.on_scan(10.0 * 86400, frame(1), [alert(2, 10.0 * 86400)], SETUP)   # через 10 діб: перший запис старший за retention
    assert read_replay(path, 1) is None and read_replay(path, 2) is not None


def stored(r):
    return [i for (i,) in r.db.execute("SELECT incident_id FROM incident_replays ORDER BY incident_id").fetchall()]


def fill(r, n, size=1000, ts=0.0):
    """n готових записів по size байтів, від найстарішого."""
    for i in range(1, n + 1):
        r.db.execute("INSERT INTO incident_replays (incident_id, ts, complete, data) VALUES (?,?,1,?)", (i, ts + i, b"x" * size))
    r.db.commit()


def quiet(r, start, seconds):
    for i in range(seconds):
        r.on_scan(start + i, frame(1), [], SETUP)


def test_a_long_backlog_is_removed_in_small_batches(tmp_path):
    """Після довгої паузи застарілих записів тисячі: одним махом вони тримали б базу, поки чекають тривоги."""
    r, _ = rec(tmp_path, ReplayOptions(retention_days=1))
    fill(r, 3 * PURGE_BATCH)
    now = 10 * 86400.0
    r.on_scan(now, frame(1), [], SETUP)
    assert len(stored(r)) == 2 * PURGE_BATCH and stored(r)[0] == PURGE_BATCH + 1
    quiet(r, now + 1, 30)   # тривог нема, а черга однаково розходиться
    assert stored(r) == []


def test_size_limit_removes_the_oldest_first(tmp_path, caplog):
    r, _ = rec(tmp_path, ReplayOptions(before_s=1.0, after_s=1.0, max_mb=0.01))
    fill(r, 15)   # 15 кБ за стелі 10 кБ; за віком ще свіжі
    r.on_scan(100.0, frame(1), [], SETUP)
    assert stored(r) == list(range(6, 16))
    assert "max_mb" in caplog.text
    r.on_scan(101.0, frame(1), [alert(99, 101.0)], SETUP)
    quiet(r, 102.0, 70)
    assert stored(r) == [*range(7, 16), 99]   # новий запис витіснив один найстаріший


def test_size_limit_never_removes_a_recording_in_progress(tmp_path):
    r, _ = rec(tmp_path, ReplayOptions(before_s=1.0, after_s=200.0, max_mb=0.00001))
    r.on_scan(1.0, frame(1), [alert(1, 1.0)], SETUP)
    quiet(r, 2.0, 150)
    assert stored(r) == [1]
    quiet(r, 152.0, 150)
    assert stored(r) == []


def test_size_is_counted_again_after_a_failed_write(tmp_path):
    r, _ = rec(tmp_path, ReplayOptions(before_s=1.0, after_s=1.0, max_mb=0.01))
    fill(r, 5)
    r.on_scan(100.0, frame(1), [], SETUP)
    good, r.db = r.db, Mock(execute=Mock(side_effect=sqlite3.OperationalError("disk full")))
    with pytest.raises(sqlite3.OperationalError):
        r.on_scan(101.0, frame(1), [alert(99, 101.0)], SETUP)
    r.db = good
    for i in range(20, 30):
        r.db.execute("INSERT INTO incident_replays (incident_id, ts, complete, data) VALUES (?,?,1,?)", (i, float(i), b"x" * 1000))
    r.db.commit()
    quiet(r, 102.0, 130)
    assert sum(n for (n,) in r.db.execute("SELECT length(data) FROM incident_replays").fetchall()) <= 10_000


def test_size_is_right_after_moving_to_another_database(tmp_path):
    """HA: запис почався в одній базі, а завершується в іншій, де його ще нема."""
    r, _ = rec(tmp_path, ReplayOptions(before_s=1.0, after_s=5.0))
    r.on_scan(1.0, frame(1), [alert(1, 1.0)], SETUP)
    r.rebind(sqlite3.connect(str(tmp_path / "other.db")))
    quiet(r, 2.0, 10)
    assert stored(r) == [1]
    assert r._bytes == r.db.execute("SELECT sum(length(data)) FROM incident_replays").fetchone()[0]


def test_size_is_right_after_returning_to_the_same_database(tmp_path):
    """HA: лідер віддав роль і повернув її, поки запис ще тривав. Його перша частина вже лежить у файлі."""
    r, _ = rec(tmp_path, ReplayOptions(before_s=1.0, after_s=5.0))
    r.on_scan(1.0, frame(1), [alert(1, 1.0)], SETUP)
    file = r.db
    r.rebind(sqlite3.connect(":memory:"))
    r.rebind(file)
    quiet(r, 2.0, 10)
    assert stored(r) == [1]
    assert r._bytes == r.db.execute("SELECT sum(length(data)) FROM incident_replays").fetchone()[0]


def test_unknown_incident_has_no_replay(tmp_path):
    _, path = rec(tmp_path)
    assert read_replay(path, 99) is None


def test_engine_records_real_alert_and_survives_recorder_failure(tmp_path, caplog):
    eng = Engine(default_sensors(), [Zone("z", 100, "WARNING")], db_path=str(tmp_path / "e.db"), replay=OPTS)
    eng.replay.on_scan = Mock(side_effect=RuntimeError("диск"))
    eng.tick()   # збій запису не піднімається з tick()
    assert "запис для відтворення" in caplog.text


def test_engine_without_replay_options_records_nothing(tmp_path):
    eng = _real_alert_engine(tmp_path)
    assert eng.replay is None
    assert eng.db.execute("SELECT count(name) FROM sqlite_master WHERE name='incident_replays'").fetchone() == (0,)


# ---------- API ----------
@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    rt = app.build_runtime(config.Config(mode="demo"))
    rt.engine.db.execute("INSERT INTO incidents (id, ts, track_id, level, zone, x, y, z, speed, sensors) "
                         "VALUES (1, 1, 1, 'WARNING', 'A', 0, 0, 0, 5, 'radar1')")
    rt.engine.db.commit()
    rt.engine.replay.on_scan(1.0, frame(1), [alert(1, 1.0)], SETUP)
    rt.engine.replay.flush()
    app.app.state.runtime = rt
    c = TestClient(app.app, raise_server_exceptions=False, follow_redirects=False)
    login_as(c, "viewer")
    return c


def test_viewer_can_read_replay(client):
    r = client.get("/api/incidents/1/replay")
    assert r.status_code == 200
    body = r.json()
    assert body["incident_id"] == 1 and body["complete"] is True and body["frames"][0][1][0][7] == "e"


def test_replay_404_and_no_login_401(client):
    assert client.get("/api/incidents/2/replay").status_code == 404
    client.cookies.clear()
    assert client.get("/api/incidents/1/replay").status_code == 401


def test_corrupt_replay_is_500_not_partial(client):
    client.app.state.runtime.engine.db.execute("UPDATE incident_replays SET data=? WHERE incident_id=1", (b"not zlib",))
    client.app.state.runtime.engine.db.commit()
    assert client.get("/api/incidents/1/replay").status_code == 500


def test_config_can_disable_replay(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    rt = app.build_runtime(config.Config(mode="demo", replay=config.ReplayCfg(enabled=False)))
    assert rt.engine.replay is None


def test_real_alert_produces_a_replay_with_the_track(tmp_path):
    import random

    from test_identification import Clock, events_for, make_engine
    clock = Clock()
    eng = Engine(make_engine(clock).sensors.values(), [Zone("z", 600, "WARNING")], clock=clock, min_age_s=0.0,
                 db_path=str(tmp_path / "x.db"), replay=ReplayOptions(before_s=30, after_s=5, step_s=0.5))
    rng = random.Random(3)
    ids = []
    for i in range(24):
        eng.ingest(events_for(clock, [(-100 + 2.5 * i, 100, 50)], rng, ["geran-2"]))
        ids += [a["id"] for a in eng.tick()]
        clock.now += 0.5
    assert ids, "тривога мала спрацювати"
    rp = read_replay(str(tmp_path / "x.db"), ids[0])
    assert rp["complete"] and rp["setup"]["sensors"] and rp["setup"]["zones"][0]["name"] == "z"
    assert any(f[1] for f in rp["frames"]) and rp["frames"][0][0] < 0 <= rp["frames"][-1][0]
