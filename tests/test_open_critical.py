"""Нерозглянута CRITICAL не зникає з екрана: ні від нових тривог, ні від перезапуску сервісу, ні від зміни лідера."""
import asyncio
import sqlite3
import types

import pytest

from dronewatch.service import scanning
from dronewatch.service.app_runtime import Runtime
from dronewatch.service.engine import Engine, Zone
from dronewatch.service.store import StoreError
from test_ha_engine import rows, run_until_alert
from test_identification import Clock, make_engine


def build(path, *, standby: bool = False, now: float | None = None) -> Engine:
    clock = Clock()
    if now is not None:
        clock.now = now
    return Engine(make_engine(clock).sensors.values(), [Zone("z", 600, "WARNING")], clock=clock, min_age_s=0.0,
                  db_path=str(path), standby=standby)


def raise_alerts(eng: Engine, n: int, level: str = "WARNING", first: int = 100) -> list[dict]:
    """Тривоги рушія в обхід трекера, по одній на скан."""
    out = []
    for i in range(n):
        eng.clock.now += 0.5
        a = {"ts": eng.clock.now, "track_id": first + i, "level": level, "zone": "z", "pos": [1.0, 2.0, 3.0], "speed": 9.0,
             "sensors": ["radar", "rf"], "model": None, "model_name": None, "side": "unknown", "id": 0, "status": "new",
             "reviewed_by": None, "reviewed_at": None, "review_note": None}
        eng.journal.show([a])
        eng.journal.record([a])
        out.append(a)
    return out


def frame(eng: Engine, monkeypatch) -> dict:
    """Кадр, який справді пішов би на екрани."""
    sent = []

    async def fake_broadcast(rt, access, payload):
        sent.append(payload)

    monkeypatch.setattr(scanning, "broadcast", fake_broadcast)
    rt = Runtime(engine=eng, db_path=":memory:")
    asyncio.run(scanning.scan_step(types.SimpleNamespace(state=types.SimpleNamespace()), rt))
    assert rt.scan.errors == 0, rt.scan.last_error
    return sent[0]


def ids(msg: dict) -> list[int]:
    return [a["id"] for a in msg["alerts"]]


def test_undecided_critical_is_not_pushed_out(tmp_path, monkeypatch):
    eng = build(tmp_path / "i.db")
    old = raise_alerts(eng, 1, "CRITICAL")[0]
    raise_alerts(eng, 300)   # більше, ніж рушій узагалі тримає в пам'яті
    msg = frame(eng, monkeypatch)
    assert old["id"] in ids(msg) and len(msg["alerts"]) == 31
    assert msg["alerts"][-1]["quiet"] is True and not any("quiet" in a for a in msg["alerts"][:30])   # стара: без сигналу
    assert eng.review_incident(old["id"], "confirmed", "op")
    assert old["id"] not in ids(frame(eng, monkeypatch))   # розглянута вже не тримається


def test_undecided_warning_still_scrolls_away(tmp_path, monkeypatch):
    eng = build(tmp_path / "i.db")
    raise_alerts(eng, 40)
    assert len(frame(eng, monkeypatch)["alerts"]) == 30


def test_what_does_not_fit_is_counted(tmp_path, monkeypatch):
    eng = build(tmp_path / "i.db")
    critical = raise_alerts(eng, 60, "CRITICAL")
    raise_alerts(eng, 30)
    msg = frame(eng, monkeypatch)
    assert len(msg["alerts"]) == 80 and msg["alerts_hidden"] == 10
    eng.review_incident(critical[-1]["id"], "dismissed", "op")   # звільнилось місце: показується наступна
    msg = frame(eng, monkeypatch)
    assert critical[9]["id"] in ids(msg) and msg["alerts_hidden"] == 9


def test_restart_brings_the_alerts_back(tmp_path, monkeypatch):
    path = tmp_path / "i.db"
    eng = build(path)
    old = raise_alerts(eng, 1, "CRITICAL")[0]
    decided = raise_alerts(eng, 1, "CRITICAL", first=500)[0]
    eng.review_incident(decided["id"], "dismissed", "op", "птах")
    raise_alerts(eng, 40)
    before = frame(eng, monkeypatch)
    eng.close()

    again = build(path, now=eng.clock.now + 60)
    msg = frame(again, monkeypatch)
    assert ids(msg) == ids(before) and old["id"] in ids(msg)
    assert all(a["restored"] for a in msg["alerts"])
    strip = [{k: v for k, v in a.items() if k not in ("restored", "quiet")} for a in msg["alerts"]]
    assert strip == [{k: v for k, v in a.items() if k != "quiet"} for a in before["alerts"]]
    assert again.review_incident(old["id"], "confirmed", "op")
    assert old["id"] not in ids(frame(again, monkeypatch))
    assert rows(path, "SELECT count(*) FROM incidents") == [(42,)]   # відновлення нічого не пише


def test_decision_survives_restart_on_the_card(tmp_path, monkeypatch):
    path = tmp_path / "i.db"
    eng = build(path)
    a = raise_alerts(eng, 1, "CRITICAL")[0]
    eng.review_incident(a["id"], "dismissed", "op", "птах")
    eng.close()
    shown = frame(build(path, now=eng.clock.now + 5), monkeypatch)["alerts"][0]
    assert (shown["status"], shown["reviewed_by"], shown["review_note"]) == ("dismissed", "op", "птах")


def test_alerts_older_than_a_day_stay_in_the_log(tmp_path, monkeypatch):
    path = tmp_path / "i.db"
    eng = build(path)
    raise_alerts(eng, 1, "CRITICAL")
    eng.close()
    assert frame(build(path, now=eng.clock.now + 25 * 3600), monkeypatch)["alerts"] == []


def test_old_alert_is_not_mixed_with_a_new_target(tmp_path):
    """Після перезапуску номери треків ідуть далі, а модель нового дрона не дописується в стару тривогу."""
    path = tmp_path / "i.db"
    eng = build(path)
    old = raise_alerts(eng, 1, "CRITICAL", first=7)[0]
    eng.close()
    again = build(path, now=eng.clock.now + 5)
    assert again.tracker.next_id == 8
    again.journal.backfill_models({7}, lambda _tid: {"model": "geran-2", "model_name": "Geran-2", "side": "enemy"})
    assert rows(path, f"SELECT model FROM incidents WHERE id = {old['id']}") == [(None,)]
    assert again.alerts[0]["model"] is None


def test_new_leader_shows_what_the_old_one_left(tmp_path, monkeypatch):
    path = tmp_path / "ha.db"
    a, b = build(path, standby=True), build(path, standby=True)
    a.activate(str(path), 1)
    old = raise_alerts(a, 1, "CRITICAL")[0]   # резерв цього не бачив: стартував пізніше
    run_until_alert(b)                        # а це бачив, і лідер теж
    seen = {**b.alerts[0], "id": 0}
    a.journal.record([seen])
    a.review_incident(seen["id"], "dismissed", "op")
    b.activate(str(path), 2)
    alerts = {x["id"]: x for x in frame(b, monkeypatch)["alerts"]}
    assert alerts[old["id"]]["restored"] is True
    assert alerts[seen["id"]]["status"] == "dismissed" and "restored" not in alerts[seen["id"]]   # рішення з минулого лідера
    assert len(alerts) == 2


def test_takeover_drops_cards_that_never_got_a_number(tmp_path):
    """Резерв днями тримає тривоги без номера; рішення по них неможливе, тож після підвищення їх заміняють рядки журналу."""
    path = tmp_path / "ha.db"
    b = build(path, standby=True)
    raise_alerts(b, 1, "CRITICAL")
    b.clock.now += 23 * 3600
    kept = raise_alerts(b, 1, "CRITICAL", first=200)[0]
    raise_alerts(b, 1, "WARNING", first=250)
    b.clock.now += 2 * 3600   # перша CRITICAL старша за добу, WARNING за годину: дописувати запізно
    fresh = raise_alerts(b, 1, "CRITICAL", first=300)[0]
    b.activate(str(path), 1)
    assert [x["id"] for x in b.alerts] == [fresh["id"], kept["id"]] and fresh["id"] and kept["id"]


def test_overflowing_standby_gives_up_warnings_first(tmp_path):
    b = build(tmp_path / "ha.db", standby=True)
    critical = raise_alerts(b, 1, "CRITICAL")[0]
    raise_alerts(b, 250)
    assert len(b.pending) == 200 and b.pending[0] is critical


def test_expired_criticals_do_not_crowd_out_fresh_alerts(tmp_path):
    b = build(tmp_path / "ha.db", standby=True)
    raise_alerts(b, 200, "CRITICAL")
    b.clock.now += 25 * 3600
    fresh = raise_alerts(b, 1, "WARNING")[0]
    assert b.pending == [fresh]


def test_reload_after_a_decision_keeps_alerts_that_wait_for_writing(tmp_path):
    eng = build(tmp_path / "i.db")
    critical = raise_alerts(eng, 410, "CRITICAL")
    waiting = {**critical[-1], "id": 0, "track_id": 999, "ts": eng.clock.now}
    eng.journal.show([waiting])
    eng.journal.stash([waiting])   # диск був повний, черга ще не дописана
    eng.clock.now += 120
    eng.review_incident(critical[-1]["id"], "dismissed", "op")
    assert any(a is waiting for a in eng.alerts)
    eng.tick()
    assert waiting["id"] > 0 and any(a is waiting for a in eng.alerts)


def test_critical_from_a_big_wave_still_sounds(tmp_path, monkeypatch):
    """Рій: одним сканом CRITICAL і ще 40 WARNING. Її одразу відсунуло вниз, але вона нова."""
    eng = build(tmp_path / "i.db")
    critical = raise_alerts(eng, 1, "CRITICAL")[0]
    wave = [{**critical, "id": 0, "level": "WARNING", "track_id": 200 + i} for i in range(40)]
    eng.journal.show(wave)
    eng.journal.record(wave)
    last = frame(eng, monkeypatch)["alerts"][-1]
    assert last["id"] == critical["id"] and "quiet" not in last
    eng.clock.now += 11
    assert frame(eng, monkeypatch)["alerts"][-1]["quiet"] is True


def test_more_than_memory_holds_is_counted_and_comes_back(tmp_path, monkeypatch):
    path = tmp_path / "i.db"
    eng = build(path)
    critical = raise_alerts(eng, 410, "CRITICAL")   # памʼять тримає 200 + 200
    for e in (eng, build(path, now=eng.clock.now)):   # і після перезапуску рахунок той самий
        msg = frame(e, monkeypatch)
        assert len(msg["alerts"]) + msg["alerts_hidden"] == 410
    for a in critical[-405:]:
        eng.review_incident(a["id"], "dismissed", "op")
    msg = frame(eng, monkeypatch)
    left = [a["id"] for a in msg["alerts"] if a["status"] == "new"]
    assert sorted(left) == [a["id"] for a in critical[:5]] and msg["alerts_hidden"] == 0


@pytest.mark.parametrize("error", [StoreError("OperationalError"), sqlite3.OperationalError("database is locked")])
def test_failed_reload_does_not_stop_the_takeover(tmp_path, monkeypatch, error):
    eng = build(tmp_path / "ha.db", standby=True)

    def fail(*_a):
        raise error

    monkeypatch.setattr(eng.journal, "_stored_alerts", fail)
    eng.activate(str(tmp_path / "ha.db"), 1)
    assert eng.active
