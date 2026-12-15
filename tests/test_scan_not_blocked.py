"""Запис у сховище зависає (PostgreSQL чекає синхронну репліку): скан, прийом подій і стан не мають стояти разом із ним."""
import sqlite3
import threading
import time

import pytest

from dronewatch.service import config
from dronewatch.service.app import build_engine
from dronewatch.service.audit import AuditEntry
from dronewatch.service.engine import PG_WRITE_WAIT_S, Engine, Zone
from dronewatch.service.replay import ReplayOptions
from test_ha_engine import rows, run_until_alert
from test_identification import Clock, make_engine


class StuckDb:
    """Обгортка над справжнім з'єднанням: commit чекає на `gate`, execute на `exec_gate`."""

    def __init__(self, inner):
        self.inner, self.gate, self.exec_gate = inner, threading.Event(), threading.Event()
        self.gate.set()
        self.exec_gate.set()

    def commit(self):
        assert self.gate.wait(10)
        self.inner.commit()

    def execute(self, sql, params=()):
        assert self.exec_gate.wait(10)
        return self.inner.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self.inner, name)


def build(tmp_path, *, write_wait_s: float | None, replay: ReplayOptions | None = None, standby: bool = False) -> Engine:
    clock = Clock()
    return Engine(make_engine(clock).sensors.values(), [Zone("z", 600, "WARNING")], clock=clock, min_age_s=0.0,
                  db_path=str(tmp_path / "ha.db"), standby=standby, replay=replay, write_wait_s=write_wait_s)


def stick(eng: Engine) -> StuckDb:
    """Переводить з'єднання рушія (і журналу дій, і відтворення) на обгортку з «воротами»."""
    db = StuckDb(eng.db)
    eng.db = db
    eng.audit._db = db
    if eng.replay is not None:
        eng.replay.rebind(db)
    return db


def test_scans_go_on_while_commit_is_stuck(tmp_path):
    eng = build(tmp_path, write_wait_s=0.05)
    db = stick(eng)
    db.gate.clear()
    started = time.monotonic()
    run_until_alert(eng)   # 14 сканів
    assert time.monotonic() - started < 3
    assert eng.alerts and eng.alerts[0]["id"] == 0
    assert eng.state()["stats"]["scans"] == 14
    db.gate.set()
    assert eng.flush_writes(5)
    assert eng.alerts[0]["id"] > 0
    assert rows(tmp_path / "ha.db", "SELECT count(*) FROM incidents") == [(len(eng.alerts),)]
    eng.close()


def test_stuck_audit_append_does_not_stop_scans(tmp_path):
    eng = build(tmp_path, write_wait_s=0.05)
    db = stick(eng)
    db.gate.clear()
    writer = threading.Thread(target=lambda: eng.audit.append(AuditEntry("op", "operator", "login", "", "ok", "ip")))
    writer.start()
    try:
        time.sleep(0.1)
        started = time.monotonic()
        run_until_alert(eng)
        assert time.monotonic() - started < 3
        assert eng.state()["stats"]["scans"] == 14
    finally:
        db.gate.set()
        writer.join(5)
    assert eng.flush_writes(5)
    assert rows(tmp_path / "ha.db", "SELECT count(*) FROM audit_log") == [(1,)]
    eng.close()


def test_healthy_db_returns_ids_from_tick(tmp_path):
    eng = build(tmp_path, write_wait_s=None)   # SQLite на одному вузлі: tick чекає запис до кінця, як і раніше
    seen: list[int] = []
    real_tick = eng.tick

    def tick():
        alerts = real_tick()
        seen.extend(a["id"] for a in alerts)
        return alerts

    eng.tick = tick
    run_until_alert(eng)
    assert seen and all(i > 0 for i in seen)
    eng.close()


def test_takeover_while_queued_inserts_nothing(tmp_path):
    eng = build(tmp_path, write_wait_s=0.05, standby=True)
    eng.activate(str(tmp_path / "ha.db"), 3)
    db = stick(eng)
    db.exec_gate.clear()   # запис стоїть ще до перевірки epoch
    run_until_alert(eng)
    assert eng.alerts
    other = sqlite3.connect(tmp_path / "ha.db")
    other.execute("UPDATE ha_epoch SET epoch = 4")
    other.commit()
    other.close()
    db.exec_gate.set()
    assert eng.flush_writes(5)
    assert rows(tmp_path / "ha.db", "SELECT count(*) FROM incidents") == [(0,)]
    assert eng.active is False
    assert [a["id"] for a in eng.pending] == [0] * len(eng.alerts)
    eng.close()


def test_reset_while_behind_finishes_old_replays(tmp_path):
    eng = build(tmp_path, write_wait_s=0.05, replay=ReplayOptions())
    db = stick(eng)
    db.gate.clear()
    run_until_alert(eng)
    started = time.monotonic()
    eng.reset()   # зміна розстановки під час відставання не чекає на сховище
    assert time.monotonic() - started < 1
    db.gate.set()
    assert eng.flush_writes(5)
    assert rows(tmp_path / "ha.db", "SELECT incident_id, complete FROM incident_replays") == [(a["id"], 1) for a in eng.alerts[::-1]]
    eng.close()


def test_unbounded_wait_holds_even_when_writer_is_busy(tmp_path):
    eng = build(tmp_path, write_wait_s=None, replay=ReplayOptions())
    flush = eng.replay.flush
    eng.replay.flush = lambda: (time.sleep(0.3), flush())[1]   # скидання ще пишеться, коли приходить наступний скан
    eng.reset()
    started = time.monotonic()
    eng.tick()
    assert time.monotonic() - started >= 0.25
    eng.close()


def test_review_of_unsaved_alert_finds_nothing(tmp_path):
    eng = build(tmp_path, write_wait_s=None)
    assert eng.review_incident(0, "confirmed", "op") is None
    eng.close()


@pytest.mark.parametrize(("backend", "expected"), [("sqlite", None), ("postgres", PG_WRITE_WAIT_S)])
def test_service_bounds_the_wait_only_for_postgres(backend, expected):
    cfg = config.Config(mode="demo")
    cfg = cfg.model_copy(update={"storage": cfg.storage.model_copy(update={"backend": backend})})
    eng = build_engine(cfg, list(make_engine(Clock()).sensors.values()), ":memory:")
    assert eng.write_wait_s == expected


def test_write_error_is_counted_even_when_the_scan_did_not_wait(tmp_path):
    eng = build(tmp_path, write_wait_s=0.05)

    def slow_failure(alerts):
        time.sleep(0.3)   # скан за 0,05 с не дочекається
        raise RuntimeError("диск")

    eng.journal.record = slow_failure
    run_until_alert(eng)
    assert eng.flush_writes(5)
    assert eng.stats["write_errors"] == 1 and eng.stats["scan_errors"] == 0
    eng.close()
