"""Нерозглянута CRITICAL не зникає з екрана: ні від нових тривог, ні від перезапуску сервісу, ні від зміни лідера."""
import asyncio
import sqlite3
import types

import pytest

from dronewatch.service import scanning
from dronewatch.service.app_runtime import Runtime
from dronewatch.service.engine import Engine, Zone
from dronewatch.service.journal import Journal, open_leader_db
from dronewatch.service.store import SqliteDb, StoreError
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
    b.activate(str(path), 2)
    alerts = {x["id"]: x for x in frame(b, monkeypatch)["alerts"]}
    assert alerts[old["id"]]["restored"] is True and "restored" not in alerts[seen["id"]] and len(alerts) == 2
    assert b.review_incident(old["id"], "dismissed", "op")
    b.deactivate()
    a.activate(str(path), 3)   # лідер повернувся: рішення, ухвалене без нього, видно на його картці
    assert old["status"] == "dismissed" and "restored" not in old


def takeover(tmp_path, monkeypatch, theirs: list[dict], ours: list[dict], decide: str | None = "dismissed"):
    """Старий лідер A записав theirs і розглянув першу; резерв B бачив ours. Поля тривог, at це секунда. Повертає рядки журналу й картки B."""
    path = tmp_path / "ha.db"
    a, b = build(path, standby=True), build(path, standby=True)
    a.activate(str(path), 1)
    start = a.clock.now
    for eng, seen in ((a, theirs), (b, ours)):
        for fields in seen:
            eng.clock.now = start + fields["at"]
            card = {**ALERT, "ts": eng.clock.now, **{k: v for k, v in fields.items() if k != "at"}}
            eng.journal.show([card])
            eng.journal.record([card])
    a.clock.now = b.clock.now = start + 12
    if decide:
        assert a.review_incident(1, decide, "op")
    b.clock.now += 1
    b.activate(str(path), 2)
    return rows(path, "SELECT track_id, status FROM incidents ORDER BY id"), {
        x["track_id"]: x["status"] for x in frame(b, monkeypatch)["alerts"]}


def seen(at: float, trk: int, *pos: float, **fields) -> dict:
    return {"at": at, "track_id": trk, "pos": [*pos], **fields}


ALERT = {"ts": 0.0, "track_id": 0, "level": "CRITICAL", "zone": "z", "pos": [0.0, 0.0, 50.0], "speed": 9.0, "sensors": ["radar"],
         "model": None, "model_name": None, "side": "unknown", "id": 0, "status": "new", "reviewed_by": None, "reviewed_at": None,
         "review_note": None}


@pytest.mark.parametrize(("theirs", "ours"), [
    (seen(0, 100, 1, 2, 50), seen(6, 999, 500, 0, 50)),
    (seen(0, 100, 0, 0, 20, speed=30.0, model="alpha"), seen(9, 999, 300, 0, 180, speed=30.0)),
    (seen(0, 100, 0, 0, 20, model="alpha"), seen(0, 100, 0, 0, 180, model="bravo")),   # номери треків у кожного вузла свої
    (seen(0, 100, 0, 0, 20), seen(0, 100, 0, 0, 20)),
    (seen(0, 100, 0, 0, 20), seen(0.5, 999, 3, 0, 20)),
], ids=["far", "reachable", "same-number-other-model", "identical", "close"])
@pytest.mark.parametrize("decision", ["dismissed", "confirmed"])
def test_a_decision_is_never_passed_on_by_similarity(tmp_path, monkeypatch, theirs, ours, decision):
    """Схожість не доводить, що це та сама ціль: зайва картка краща за закриту загрозу."""
    stored, _ = takeover(tmp_path, monkeypatch, [theirs], [ours], decision)
    assert stored == [(100, decision), (ours["track_id"], "new")]


def test_takeover_does_not_repeat_an_undecided_alert(tmp_path, monkeypatch):
    stored, cards = takeover(tmp_path, monkeypatch, [seen(0, 100, 1, 2, 50)], [seen(1, 7, 10, 5, 50)], None)
    assert stored == [(100, "new")] and cards == {7: "new"}


@pytest.mark.parametrize("other", [
    seen(1, 999, 80, 0, 50), seen(1, 999, 0, 0, 130), seen(0, 100, 0, 0, 50, model="bravo"), seen(11, 999, 0, 0, 50),
    seen(0, 100, 0, 0, 50, side="enemy"), seen(0, 100, 0, 0, 50)],
    ids=["place", "height", "model", "time", "side", "not-identified"])
def test_a_different_undecided_threat_gets_its_own_incident(tmp_path, monkeypatch, other):
    stored, _ = takeover(tmp_path, monkeypatch, [seen(0, 100, 0, 0, 50, model="alpha", side="friend")], [other], None)
    assert stored == [(100, "new"), (other["track_id"], "new")]


def test_one_row_answers_for_one_alert_only(tmp_path, monkeypatch):
    stored, cards = takeover(tmp_path, monkeypatch, [seen(0, 100, 0, 0, 50)], [seen(1, 7, 20, 0, 50), seen(1, 8, 5, 0, 50)], None)
    assert stored == [(100, "new"), (7, "new")] and cards == {7: "new", 8: "new"}   # рядок дістався ближчій


@pytest.mark.parametrize("decision", ["dismissed", "confirmed"])
@pytest.mark.parametrize("fail_at", [1, 2, None], ids=["first-insert", "second-insert", "commit"])
def test_interrupted_takeover_does_not_pass_a_decision_on(tmp_path, monkeypatch, decision, fail_at):
    """Перше підвищення зірвалось посеред запису: повтор не має права на чужий розглянутий рядок, хоч би як він був схожий."""
    path = tmp_path / "ha.db"
    a, b = build(path, standby=True), build(path, standby=True)
    a.activate(str(path), 1)
    at = a.clock.now
    theirs = {**ALERT, "ts": at, "track_id": 100, "side": "friend"}
    a.journal.show([theirs])
    a.journal.record([theirs])
    ours = [{**ALERT, "ts": at - 1, "track_id": 99, "side": "enemy"}, {**ALERT, "ts": at, "track_id": 100, "side": "enemy"}]
    for card in ours:
        b.journal.show([card])
        b.journal.record([card])
    a.clock.now = b.clock.now = at + 12
    assert a.review_incident(1, decision, "op")

    insert, calls = b.journal._insert_incident, []

    def flaky(*args, **kw):
        calls.append(1)
        if len(calls) == (fail_at or 3):
            raise StoreError("OperationalError")
        return insert(*args, **kw)

    with monkeypatch.context() as m:
        m.setattr(b.journal, "_insert_incident", flaky)
        if fail_at is None:
            m.setattr(SqliteDb, "commit", lost_answer(SqliteDb.commit, lambda: len(calls) == 2))
        with pytest.raises(StoreError):
            b.activate(str(path), 2)
    assert not b.journal.active and b.pending == ours
    b.activate(str(path), 3)   # не «database is locked»: зірвана спроба нічого за собою не тримає
    assert rows(path, "SELECT track_id, side, status FROM incidents ORDER BY id") == [
        (100, "friend", decision), (99, "enemy", "new"), (100, "enemy", "new")]   # і без дублів, коли commit таки дійшов
    assert [(x["id"], x["status"]) for x in ours] == [(2, "new"), (3, "new")]


BRAVO = {"model": "bravo", "model_name": "Bravo", "side": "enemy"}


def pair(tmp_path, theirs: dict, ours: dict):
    """A веде й записав theirs, резерв B тримає ours; обидві в той самий час у тій самій зоні. Повертає шлях, A, B і обидві картки."""
    path = tmp_path / "ha.db"
    a, b = build(path, standby=True), build(path, standby=True)
    a.activate(str(path), 1)
    cards = [{**ALERT, "ts": a.clock.now, **fields} for fields in (theirs, ours)]
    for eng, card in zip((a, b), cards, strict=True):
        eng.journal.show([card])
        eng.journal.record([card])
    return path, a, b, *cards


@pytest.mark.parametrize("decision", ["dismissed", "confirmed"])
def test_a_card_identified_after_takeover_does_not_share_a_known_friend(tmp_path, decision):
    """Лідер знав, що то свій; резерв бачив поруч невідому ціль, і вже після підвищення RF назвав її ворогом."""
    friend = {"track_id": 100, "pos": [0.0, 0.0, 50.0], "side": "friend", "model": "alpha", "model_name": "Alpha"}
    path, _, b, _, enemy = pair(tmp_path, friend, {"track_id": 999, "pos": [45.0, 0.0, 50.0]})
    b.activate(str(path), 2)
    b.journal.backfill_models({999}, lambda _tid: BRAVO)
    assert b.review_incident(1, decision, "op")
    assert enemy["id"] == 2 and enemy["status"] == "new"
    assert rows(path, "SELECT id, track_id, model, status FROM incidents ORDER BY id") == [
        (1, 100, "alpha", decision), (2, 999, "bravo", "new")]


ALPHA = {"model": "alpha", "model_name": "Alpha", "side": "friend"}
STORED = "SELECT id, track_id, x, model, COALESCE(status,'new') FROM incidents ORDER BY id"


def shared(tmp_path):
    """Дві невідомі поруч, кожну бачив лише один вузол: після підвищення B обидві картки мають номер 1. Рядок створив A."""
    path, a, b, mine, theirs = pair(tmp_path, {"track_id": 100}, {"track_id": 999, "pos": [45.0, 0.0, 50.0]})
    b.activate(str(path), 2)
    assert mine["id"] == theirs["id"] == 1
    return path, a, b, mine, theirs


def swap(old: Engine, new: Engine, path, epoch: int) -> None:
    old.deactivate()
    new.activate(str(path), epoch)


@pytest.mark.parametrize("decision", ["dismissed", "confirmed", None])
def test_an_identified_card_leaves_the_shared_incident(tmp_path, monkeypatch, decision):
    """B упізнав свою ціль: у неї власний інцидент зі своїм місцем, а рядок A не змінено й рішення B його не торкається."""
    path, a, b, mine, theirs = shared(tmp_path)
    b.journal.backfill_models({999}, lambda _tid: ALPHA)
    assert theirs["id"] == 2 and sorted(ids(frame(b, monkeypatch))) == [1, 2]   # інцидент A теж видно
    if decision:
        assert b.review_incident(theirs["id"], decision, "op")
    swap(b, a, path, 3)
    shown = {x["id"]: (x["track_id"], x["model"], x["status"]) for x in frame(a, monkeypatch)["alerts"]}   # ще до нового RF
    assert shown == {1: (100, None, "new"), 2: (999, "alpha", decision or "new")}
    a.journal.backfill_models({100}, lambda _tid: BRAVO)
    assert rows(path, STORED) == [(1, 100, 0.0, "bravo", "new"), (2, 999, 45.0, "alpha", decision or "new")]
    assert (mine["id"], mine["status"], mine["reviewed_by"]) == (1, "new", None)


@pytest.mark.parametrize("decision", ["dismissed", "confirmed"])
def test_a_card_identified_after_a_decision_is_open_again(tmp_path, decision):
    path, _, b, _, theirs = shared(tmp_path)
    assert b.review_incident(1, decision, "op")   # про невідому ціль
    b.journal.backfill_models({999}, lambda _tid: BRAVO)
    assert (theirs["id"], theirs["status"], theirs["reviewed_by"]) == (2, "new", None)
    assert rows(path, STORED) == [(1, 100, 0.0, None, decision), (2, 999, 45.0, "bravo", "new")]


@pytest.mark.parametrize("known", [True, False], ids=["identified", "unidentified"])
@pytest.mark.parametrize("decision", ["dismissed", "confirmed", None])
def test_a_returning_leader_does_not_take_what_happened_to_the_row_without_it(tmp_path, monkeypatch, decision, known):
    """Навпаки: A повернувся, упізнав і розглянув свою ціль. Картка B на той самий рядок не має цього успадкувати."""
    path, a, b, _, theirs = shared(tmp_path)
    swap(b, a, path, 3)
    if known:
        a.journal.backfill_models({100}, lambda _tid: ALPHA)
    if decision:
        assert a.review_incident(1, decision, "op")
    swap(a, b, path, 4)
    model = "alpha" if known else None
    apart = known or decision is not None
    assert theirs["status"] == "new" and theirs["id"] == (2 if apart else 1)
    want = [(1, 100, 0.0, model, decision or "new")] + ([(2, 999, 45.0, None, "new")] if apart else [])
    assert rows(path, STORED) == want
    assert sorted(ids(frame(b, monkeypatch))) == [r[0] for r in want]
    swap(b, a, path, 5)
    swap(a, b, path, 6)
    assert rows(path, STORED) == want   # повторні зміни лідера нічого не множать


@pytest.mark.parametrize("decision", ["dismissed", "confirmed"])
def test_a_decision_from_another_node_ends_when_the_target_is_identified(tmp_path, decision):
    """B вирішив про невідому ціль, а A потім упізнав свою. Чи про неї було те рішення, невідомо: вона знову нерозглянута."""
    path, a, b, mine, _ = shared(tmp_path)
    assert b.review_incident(1, decision, "op")
    swap(b, a, path, 3)
    assert mine["status"] == decision   # поки обидві невпізнані, це один інцидент
    a.journal.backfill_models({100}, lambda _tid: BRAVO)
    assert (mine["id"], mine["status"], mine["reviewed_by"]) == (2, "new", None)
    assert rows(path, STORED) == [(1, 100, 0.0, None, decision), (2, 100, 0.0, "bravo", "new")]


@pytest.mark.parametrize("decision", ["dismissed", "confirmed"])
@pytest.mark.parametrize("scan", [False, True], ids=["identified-at-once", "scan-in-between"])
def test_a_failed_read_at_takeover_does_not_hide_a_remote_decision(tmp_path, monkeypatch, decision, scan):
    """Журнал не прочитався саме при підвищенні. Це не доказ, що без нас нічого не вирішили."""
    path, a, b, mine, _ = shared(tmp_path)
    assert b.review_incident(1, decision, "op")   # дивлячись на 999
    b.deactivate()
    with monkeypatch.context() as m:
        m.setattr(a.journal, "_stored_alerts", failing)
        a.activate(str(path), 3)
    assert mine["status"] == "new"
    if scan:   # наступний скан читає знову
        a.journal.retry_pending()
        assert mine["status"] == decision
    a.journal.backfill_models({100}, lambda _tid: BRAVO)
    assert (mine["id"], mine["status"]) == (2, "new")
    assert rows(path, STORED) == [(1, 100, 0.0, None, decision), (2, 100, 0.0, "bravo", "new")]
    a.deactivate()
    a.activate(str(path), 4)
    assert {x["id"]: x["status"] for x in frame(a, monkeypatch)["alerts"]} == {1: decision, 2: "new"}


def test_alerts_come_back_once_the_log_can_be_read(tmp_path, monkeypatch):
    path = tmp_path / "i.db"
    eng = build(path)
    old = raise_alerts(eng, 1, "CRITICAL")[0]
    eng.close()
    with monkeypatch.context() as m:
        m.setattr(Journal, "_stored_alerts", failing)
        again = build(path, now=eng.clock.now + 60)
    assert again.alerts == []
    assert again.tracker.next_id == 1
    assert ids(frame(again, monkeypatch)) == [old["id"]]   # перший же скан читає журнал знову
    assert again.tracker.next_id == old["track_id"] + 1    # і нова ціль не візьме номера старої


def failing(*_args):
    raise StoreError("read failed")


def test_own_decision_on_a_shared_card_stays(tmp_path):
    path, a, b, _, theirs = shared(tmp_path)
    assert b.review_incident(1, "dismissed", "op")
    swap(b, a, path, 3)
    swap(a, b, path, 4)
    assert theirs["id"] == 1 and theirs["status"] == "dismissed" and len(rows(path, STORED)) == 1


def test_failed_takeover_frees_the_store_even_if_going_back_fails(tmp_path, monkeypatch):
    """Другий збій, уже під час повернення в резерв, не має лишити базу замкненою."""
    path = tmp_path / "ha.db"
    b = build(path, standby=True)
    raise_alerts(b, 2, "CRITICAL")
    waiting, insert, calls = list(b.pending), b.journal._insert_incident, []

    def flaky(*args, **kw):
        calls.append(1)
        if len(calls) == 2:
            raise StoreError("OperationalError")
        return insert(*args, **kw)

    def rebind(db):
        if calls:
            raise sqlite3.OperationalError("disk I/O error")

    standby_db = b.journal.db
    with monkeypatch.context() as m:
        m.setattr(b.journal, "replay", types.SimpleNamespace(rebind=rebind))
        m.setattr(b.journal, "_insert_incident", flaky)
        candidate = open_leader_db(str(path), 2)
        with pytest.raises(StoreError):
            b.journal.adopt(candidate, 2)
        with pytest.raises(sqlite3.ProgrammingError):   # закрита, хоч посилання на неї ще живе
            candidate.execute("SELECT 1")
    assert b.journal.db is standby_db and b.pending == waiting and not b.journal.active
    b.activate(str(path), 3)
    assert rows(path, "SELECT count(*) FROM incidents") == [(2,)]


def lost_answer(commit, when):
    """commit, що дійшов до бази, але відповідь на який загубилась."""
    def wrapped(self):
        commit(self)
        if when():
            raise StoreError("OperationalError")
    return wrapped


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


def test_a_new_leader_skips_known_numbers_before_its_first_scan(tmp_path):
    """Номер старої цілі не має дістатись новій уже в першому скані після того, як резерв став лідером."""
    path = tmp_path / "i.db"
    eng = build(path)
    raise_alerts(eng, 1, "CRITICAL", first=7)
    eng.close()
    standby = build(tmp_path / "unused.db", standby=True, now=eng.clock.now + 5)
    assert standby.tracker.next_id == 1
    standby.activate(str(path), 1)
    assert [a["track_id"] for a in standby.alerts] == [7]
    assert standby.tracker.next_id == 8
