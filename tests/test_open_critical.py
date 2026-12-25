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


def takeover(tmp_path, monkeypatch, theirs: list[tuple], ours: list[tuple], *, review_after: float | None = 1.0):
    """Старий лідер A записав theirs, резерв B бачив ours: (секунда, трек, x, y, рішення). Повертає рядки журналу й картки B."""
    path = tmp_path / "ha.db"
    a, b = build(path, standby=True), build(path, standby=True)
    a.activate(str(path), 1)
    start = a.clock.now
    for eng, seen in ((a, theirs), (b, ours)):
        for at, trk, x, y, *_ in seen:
            eng.clock.now = start + at
            card = {**ALERT, "ts": eng.clock.now, "track_id": trk, "pos": [x, y, 50.0]}
            eng.journal.show([card])
            eng.journal.record([card])
    for card, (*_, decision) in zip(reversed(a.alerts), theirs, strict=True):
        if decision != "new":
            a.clock.now = max(card["ts"], *(start + o[0] for o in ours)) + review_after if review_after else card["ts"]
            assert a.review_incident(card["id"], decision, "op")
    a.clock.now = b.clock.now = start + 7200
    b.activate(str(path), 2)
    return rows(path, "SELECT track_id, status FROM incidents ORDER BY id"), {
        x["track_id"]: x["status"] for x in frame(b, monkeypatch)["alerts"]}


ALERT = {"ts": 0.0, "track_id": 0, "level": "CRITICAL", "zone": "z", "pos": [0.0, 0.0, 50.0], "speed": 9.0, "sensors": ["radar"],
         "model": None, "model_name": None, "side": "unknown", "id": 0, "status": "new", "reviewed_by": None, "reviewed_at": None,
         "review_note": None}


def test_takeover_keeps_a_threat_the_old_leader_never_saw(tmp_path, monkeypatch):
    """Резерв бачив іншу ціль у тій самій зоні за 6 с: рішення по чужій тривозі не має її закрити."""
    stored, cards = takeover(tmp_path, monkeypatch, [(0, 100, 1, 2, "dismissed")], [(6, 999, 500, 0)])
    assert stored == [(100, "dismissed"), (999, "new")]
    assert cards == {100: "dismissed", 999: "new"}


def test_takeover_links_the_same_target_seen_slightly_differently(tmp_path, monkeypatch):
    stored, cards = takeover(tmp_path, monkeypatch, [(0, 100, 1, 2, "dismissed")], [(1, 7, 10, 5)])
    assert stored == [(100, "dismissed")] and cards == {7: "dismissed"}


def test_takeover_does_not_guess_which_of_two_close_targets_was_dismissed(tmp_path, monkeypatch):
    """Двоє поруч: лідер бачив обох і відхилив одного, резерв бачив одного або обох. Зайва картка краща за закриту загрозу."""
    theirs = [(0, 100, 0, 0, "dismissed"), (0, 101, 30, 0, "new")]
    stored, cards = takeover(tmp_path, monkeypatch, theirs, [(0.5, 7, 14, 0), (0.5, 8, 16, 0)])
    assert cards[7] == cards[8] == "new"
    assert stored[:2] == [(100, "dismissed"), (101, "new")] and len(stored) == 3


def test_takeover_two_close_targets_and_one_decided_row(tmp_path, monkeypatch):
    stored, cards = takeover(tmp_path, monkeypatch, [(0, 100, 0, 0, "dismissed")], [(0.5, 7, 5, 0), (0.5, 8, 20, 0)])
    assert cards[7] == cards[8] == "new" and len(stored) == 3


def test_a_decision_made_before_the_threat_appeared_does_not_cover_it(tmp_path, monkeypatch):
    stored, cards = takeover(tmp_path, monkeypatch, [(0, 100, 1, 2, "dismissed")], [(4, 7, 10, 5)], review_after=None)
    assert stored == [(100, "dismissed"), (7, "new")] and cards[7] == "new"


def test_a_retried_alert_is_not_taken_for_another_one_already_on_screen(tmp_path):
    """Друга ціль поруч із першою, а запис другої не підтверджено: рядок першої вже має свою картку."""
    path = tmp_path / "i.db"
    eng = build(path)
    raise_alerts(eng, 1, "CRITICAL")
    second = {**ALERT, "ts": eng.clock.now + 2, "track_id": 101, "pos": [5.0, 2.0, 3.0]}
    eng.journal.show([second])
    eng.journal.stash([second])
    eng.journal.retry_pending()
    assert rows(path, "SELECT track_id FROM incidents ORDER BY id") == [(100,), (101,)] and second["id"] == 2


def test_takeover_with_a_row_that_has_no_position(tmp_path, monkeypatch):
    path = tmp_path / "ha.db"
    a, b = build(path, standby=True), build(path, standby=True)
    a.activate(str(path), 1)
    raise_alerts(a, 1, "CRITICAL")
    a.journal.db.execute("UPDATE incidents SET x = NULL, y = NULL, speed = NULL")
    a.journal.db.commit()
    raise_alerts(b, 1, "CRITICAL", first=999)
    b.activate(str(path), 2)
    assert rows(path, "SELECT track_id FROM incidents ORDER BY id") == [(100,), (999,)]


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
