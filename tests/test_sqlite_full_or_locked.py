"""Справжній SQLite на повному або заблокованому диску: тривога не губиться, скани йдуть далі, збій видно, після повернення один рядок."""
import asyncio
import logging
import sqlite3
import time
import types

import pytest

from dronewatch.service import scanning
from dronewatch.service.app_runtime import Runtime
from dronewatch.service.audit import AuditEntry, AuditError
from dronewatch.service.engine import WRITE_WAIT_S, Engine, Zone
from dronewatch.service.replay import ReplayOptions
from test_ha_engine import rows, run_until_alert
from test_identification import Clock, make_engine

FILLER = "INSERT INTO incidents (ts, zone, level, sensors) VALUES (0, 'filler', 'WARNING', ?)"
REAL = "SELECT count(*) FROM incidents WHERE zone <> 'filler'"


class Full:
    """Диск повний: файл не може вирости, а вільного місця в його сторінках уже нема."""

    def __init__(self, eng: Engine, path: str) -> None:
        self.db = eng.db
        self.db.execute(f"PRAGMA max_page_count = {self.db.execute('PRAGMA page_count').fetchone()[0]}")
        for size in (500, 50, 1):
            with pytest.raises(sqlite3.OperationalError, match="full"):
                self._fill(size)
            self.db.rollback()

    def _fill(self, size: int) -> None:
        while True:
            self.db.execute(FILLER, ("x" * size,))
            self.db.commit()

    def repair(self) -> None:
        self.db.execute("PRAGMA max_page_count = 100000")


class Locked:
    """Файл тримає інша програма."""

    def __init__(self, eng: Engine, path: str) -> None:
        eng.db.execute("PRAGMA busy_timeout = 0")
        self.other = sqlite3.connect(path)
        self.other.execute("BEGIN EXCLUSIVE")

    def repair(self) -> None:
        self.other.rollback()
        self.other.close()


def build(tmp_path, **kw) -> tuple[Engine, str]:
    clock, path = Clock(), str(tmp_path / "i.db")
    return Engine(make_engine(clock).sensors.values(), [Zone("z", 600, "WARNING")], clock=clock, min_age_s=0.0,
                  db_path=path, **kw), path


@pytest.mark.parametrize("trouble", [Full, Locked])
def test_alert_is_kept_and_written_once_after_recovery(tmp_path, caplog, trouble):
    eng, path = build(tmp_path, replay=ReplayOptions())
    bad = trouble(eng, path)
    with caplog.at_level(logging.ERROR, logger="dronewatch"):
        run_until_alert(eng, 20)   # жоден tick не падає
    assert eng.alerts and len(eng.pending) == len(eng.alerts) and all(a["id"] == 0 for a in eng.alerts)
    assert not eng.db._c.in_transaction   # напівтранзакції на спільному з'єднанні нема
    assert eng.db_healthy is False and eng.stats["write_errors"] > 0
    assert len([r for r in caplog.records if "тривоги лишаються" in r.getMessage()]) == 1   # один рядок на аварію
    bad.repair()
    eng.tick()
    eng.tick()
    assert not eng.pending and eng.db_healthy is True
    assert rows(path, REAL) == [(len(eng.alerts),)]
    for a in eng.alerts:
        assert rows(path, f"SELECT ts, zone, failover FROM incidents WHERE id = {a['id']}") == [(a["ts"], "z", None)]
    eng.close()


@pytest.mark.parametrize("trouble", [Full, Locked])
def test_screen_gets_every_frame_and_tracker_is_not_reset(tmp_path, monkeypatch, trouble):
    eng, path = build(tmp_path)
    bad = trouble(eng, path)   # змінна тримає чужий замок: без неї зʼєднання прибрав би збирач сміття
    frames, resets = [], []

    async def fake_broadcast(rt, access, payload):
        frames.append(payload)

    monkeypatch.setattr(scanning, "broadcast", fake_broadcast)
    monkeypatch.setattr(eng, "reset", lambda: resets.append(1))
    rt = Runtime(engine=eng, db_path=path)
    app = types.SimpleNamespace(state=types.SimpleNamespace())
    tick = eng.tick

    def scan() -> list:   # події подає run_until_alert, а скан робить scan_step
        eng.tick = tick
        try:
            asyncio.run(scanning.scan_step(app, rt))
        finally:
            eng.tick = scan
        return []

    eng.tick = scan
    run_until_alert(eng, 20)
    assert len(frames) == 20 and not resets and rt.scan.errors == 0
    assert eng.alerts and eng.pending
    bad.repair()


def test_second_drone_in_the_same_zone_is_not_taken_for_a_duplicate(tmp_path):
    """Незаписане в SQLite точно не записане: сусідня тривога (та сама зона, рівень, секунди) це інша ціль, а не копія."""
    eng, path = build(tmp_path)
    run_until_alert(eng, 20)
    first = eng.alerts[0]
    second = {**first, "id": 0, "track_id": 999, "ts": first["ts"] + 1}
    bad = Locked(eng, path)
    eng.journal.record([second])
    bad.repair()
    eng.tick()
    assert second["id"] not in (0, first["id"])
    assert rows(path, "SELECT count(*) FROM incidents WHERE track_id = 999") == [(1,)]


def test_long_outage_does_not_drop_alerts(tmp_path):
    eng, path = build(tmp_path)
    bad = Locked(eng, path)
    run_until_alert(eng, 20)
    shown = len(eng.alerts)
    eng.clock.now += 8 * 3600   # диск повний цілу ніч
    bad.repair()
    eng.tick()
    assert shown and rows(path, REAL) == [(shown,)]


def test_failed_commit_leaves_no_number_on_screen(tmp_path, monkeypatch):
    """Номер рядка, якого нема в журналі, дістався б наступній тривозі, і рішення оператора пішло б не туди."""
    eng, path = build(tmp_path)
    real, broken = eng.db.commit, [True]

    def commit() -> None:
        if broken[0]:
            raise sqlite3.OperationalError("disk I/O error")
        real()

    monkeypatch.setattr(eng.db, "commit", commit)
    run_until_alert(eng, 20)
    assert eng.pending and all(a["id"] == 0 for a in eng.alerts)
    broken[0] = False
    eng.tick()
    assert rows(path, REAL) == [(len(eng.alerts),)] and all(a["id"] for a in eng.alerts)


def test_scan_does_not_wait_for_a_locked_file(tmp_path):
    eng, path = build(tmp_path, write_wait_s=WRITE_WAIT_S)
    bad = Locked(eng, path)
    eng.db.execute("PRAGMA busy_timeout = 1500")
    started = time.monotonic()
    run_until_alert(eng, 20)
    assert time.monotonic() - started < 1.5
    bad.repair()
    assert eng.flush_writes(10)
    eng.tick()
    assert eng.flush_writes(10)
    assert eng.alerts and rows(path, REAL) == [(len(eng.alerts),)]
    eng.close()


def test_operator_decision_stays_fail_closed(tmp_path):
    eng, path = build(tmp_path)
    run_until_alert(eng, 20)
    iid = eng.alerts[0]["id"]
    bad = Full(eng, path)
    entry = AuditEntry("op", "operator", "review", str(iid), "ok", "ip")
    with pytest.raises(AuditError):
        eng.review_incident(iid, "confirmed", "op", "n" * 500, audit=entry)
    with pytest.raises(sqlite3.OperationalError):
        eng.review_incident(iid, "confirmed", "op", "n" * 500)
    assert eng.alerts[0]["status"] == "new" and not eng.db._c.in_transaction
    bad.repair()
    assert rows(path, "SELECT count(*) FROM incident_reviews") == [(0,)]
    assert eng.review_incident(iid, "confirmed", "op", audit=entry)["status"] == "confirmed"
