"""Журнал інцидентів і роль лідер/резерв: сховище, запис тривог, дописування після паузи, рішення оператора.
Усе, що торкається сховища, робиться під db_lock (його ж бере AuditLog). db_lock ніколи не береться під Engine.lock: запис
може довго чекати на репліку, а скан і прийом подій не мають стояти разом із ним. Виняток зі списку: show() міняє лише
список тривог у пам'яті, його кличе Engine під своїм замком."""
import contextlib
import logging
import math
import sqlite3
import threading
from collections.abc import Callable, Container, Mapping
from typing import Any, NamedTuple, NotRequired, TypedDict

from dronewatch.service.audit import AuditEntry, AuditError, AuditLog
from dronewatch.service.ha import FencedError, NotActiveError
from dronewatch.service.replay import ReplayOptions, ReplayRecorder
from dronewatch.service.rf_changes import RFChange
from dronewatch.service.schema import ensure_schema
from dronewatch.service.store import STORE_ERRORS, Db, GuardedDb, SqliteStore, Store, StoreError
from dronewatch.service.zones import Level

log = logging.getLogger("dronewatch.engine")   # та сама назва, що була: на неї можуть бути налаштовані фільтри логів

VALID_REVIEW_STATUSES: tuple[str, ...] = ("new", "confirmed", "dismissed")
MAX_REVIEW_NOTE = 500
MAX_PENDING_AGE_S = 3600.0   # тривога без запису старша за це при підвищенні не дописується (на екрані вона давно була)
DEDUP_WINDOW_S = 10.0   # той самий інцидент у лідера й резерву: та сама зона й рівень, час у межах стільки секунд
DEDUP_NEAR_M = 50.0   # і те саме місце, з висотою; лише проти дублів у журналі, рішення оператора так не переходить
KEEP_RECENT, KEEP_OPEN = 200, 200   # тривог у памʼяті: найновіші + старіші нерозглянуті CRITICAL
SHOW_RECENT, SHOW_OPEN = 30, 50     # те саме в кадрі для екрана; решту нерозглянутих рахує alerts_hidden
RESTORE_S = 86400.0   # після старту на екран вертаються тривоги за добу; старіші лишаються в журналі
QUIET_AFTER_S = 10.0   # молодша тривога звучить, навіть коли десятки інших того ж скану одразу відсунули її вниз
NO_NUMBER_S = 60.0   # тривогу без номера, старшу за це, при підвищенні замінюють рядки журналу
_CARD = ("id, ts, track_id, level, zone, x, y, z, speed, sensors, model, model_name, COALESCE(side,'unknown'), "
         "COALESCE(status,'new'), reviewed_by, reviewed_at, review_note")
_OPEN = "level = 'CRITICAL' AND COALESCE(status,'new') = 'new'"
MAX_PENDING = 200   # тривог, піднятих без чинної оренди, що чекають запису (найновіші)


class Known(NamedTuple):
    """Рядок журналу, з яким звіряють тривогу без запису."""
    id: int
    zone: str
    level: str
    ts: float
    track_id: int
    x: float | None
    y: float | None
    z: float | None
    model: str | None
    side: str


class Alert(TypedDict):
    ts: float
    track_id: int
    level: Level
    zone: str
    pos: list[float]
    speed: float
    sensors: list[str]
    model: str | None        # модель за RF-ідентифікацією (None, якщо невідома)
    model_name: str | None
    side: str                # friend | enemy | unknown
    id: int                  # rowid у журналі incidents
    status: str              # new | confirmed | dismissed (рішення оператора; нічого не пригнічує)
    reviewed_by: str | None
    reviewed_at: float | None
    review_note: str | None
    restored: NotRequired[bool]   # прочитана з журналу: номер треку з іншого сеансу, з живими цілями не повʼязана
    quiet: NotRequired[bool]      # лише в кадрі: стара, ще не розглянута; екран показує її без сигналу


def _distance(a: Alert, r: Known) -> float | None:
    """Метри між тривогою і рядком журналу; None: різні тривоги або порівняти не можна."""
    if r.zone != a["zone"] or r.level != a["level"] or abs(r.ts - a["ts"]) > DEDUP_WINDOW_S or r.x is None or r.y is None or r.z is None:
        return None
    if (r.model, r.side) != (a["model"], a["side"]):   # і «одна впізнана, друга ні»: оператор вирішує про те, що бачить на картці
        return None
    apart = math.dist((r.x, r.y, r.z), a["pos"])
    return apart if apart <= DEDUP_NEAR_M else None


def _match(alerts: list[Alert], known: list[Known]) -> dict[int, int]:
    """Які тривоги вже є в журналі: номер у alerts -> id рядка; рядок дістається не більш як одній тривозі, найближчій.
    known: лише нерозглянуті рядки. Схожість не доводить, що це та сама ціль, тому розглянутий рядок не дістається нікому: чуже
    рішення закрило б загрозу. Зайва картка краща."""
    found: dict[int, int] = {}
    used: set[int] = set()
    pairs = sorted((d, abs(r.ts - a["ts"]), i, r.id) for i, a in enumerate(alerts) for r in known if (d := _distance(a, r)) is not None)
    for _, _, i, rid in pairs:
        if i not in found and rid not in used:
            found[i] = rid
            used.add(rid)
    return found


def _keep(alerts: list[Alert], recent: int) -> tuple[list[Alert], list[Alert]]:
    """(найновіші, старіші за них нерозглянуті CRITICAL). Нові тривоги не мають виштовхувати загрозу, якої ніхто не розглянув."""
    return alerts[:recent], [a for a in alerts[recent:] if a["level"] == "CRITICAL" and a["status"] == "new"]


def open_db(target: "str | Store") -> Db:
    """Відкриває сховище (шлях до файлу SQLite чи Store) і створює/мігрує таблиці рушія."""
    store = SqliteStore(target) if isinstance(target, str) else target
    db = store.connect()
    try:
        ensure_schema(db)
    except BaseException:
        db.close()
        raise
    return GuardedDb(store, db) if store.kind == "postgres" else db


def _claim_epoch(db: Db, epoch: int) -> None:
    """Записує epoch у файл/БД, якщо там не новіший (інакше FencedError зі збереженим)."""
    if db.dialect == "postgres":
        row = db.execute("INSERT INTO ha_epoch (id, epoch) VALUES (1, ?) ON CONFLICT (id) DO UPDATE SET epoch = excluded.epoch "
                         "WHERE ha_epoch.epoch <= excluded.epoch RETURNING epoch", (epoch,)).fetchone()
        if row is None:
            stored = int(db.execute("SELECT epoch FROM ha_epoch WHERE id = 1").fetchone()[0])
            db.rollback()
            raise FencedError(f"у БД epoch {stored} новіший за {epoch}", stored=stored)
        db.commit()
        return
    db.execute("BEGIN IMMEDIATE")
    row = db.execute("SELECT epoch FROM ha_epoch").fetchone()
    if row is not None and row[0] > epoch:
        db.rollback()
        raise FencedError(f"у файлі БД epoch {row[0]} новіший за {epoch}", stored=int(row[0]))
    db.execute("INSERT INTO ha_epoch (id, epoch) VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET epoch = excluded.epoch", (epoch,))
    db.commit()


def open_leader_db(target: "str | Store", epoch: int) -> Db:
    """Перший крок підвищення, без замка (тут можна чекати на сховище): відкриває його й захоплює запобіжник epoch."""
    db = open_db(target)
    try:
        _claim_epoch(db, epoch)
    except BaseException:
        db.close()
        raise
    return db


class Journal:
    def __init__(self, db_path: str, *, standby: bool, replay: ReplayOptions | None, clock: Callable[[], float]) -> None:
        self.db_lock = threading.Lock()
        self._clock = clock
        # HA: резерв працює на :memory:, тож його побічні ефекти нешкідливі; справжній файл відкриває activate()
        self.active = not standby
        self.epoch: int | None = None
        self.alerts: list[Alert] = []           # в памʼяті останні й нерозглянуті; повний журнал у SQLite
        self._beyond = 0   # нерозглянутих CRITICAL, що не вмістились і в памʼять: вони лише в журналі
        self._alerts_lock = threading.Lock()    # на підміну списку: show() іде зі скану, restore() з потоку підвищення
        self.pending: list[Alert] = []   # тривоги, підняті без чинної оренди: записуються при підвищенні (failover=1)
        # Картки, чий рядок створив або розглянув інший вузол: схожа тривога, але чи та сама ціль, невідомо. Рядок уточнює лише
        # та тривога, що його створила, тож упізнана картка дістає власний інцидент (backfill_models, _part)
        self._linked: list[Alert] = []
        self._unread = False   # restore() не прочитав журналу: на картках може бракувати рішень, ухвалених без нас
        self.write_failures = 0   # невдалі спроби запису в SQLite; Engine переносить їх у stats.write_errors
        self._sqlite_down = False   # останній запис тривог у SQLite не вдався (для PostgreSQL це знає GuardedDb)
        self.db = open_db(":memory:" if standby else db_path)
        self.replay = ReplayRecorder(self.db, replay) if replay is not None else None   # None: відтворення вимкнено
        self.audit = AuditLog(self.db, self.db_lock)   # той самий файл БД; append бере замок, тож під замком лише append_locked
        if not standby:
            self.restore()

    @property
    def healthy(self) -> bool:
        """False, коли сховище зараз недоступне: PostgreSQL не відповідає або SQLite не прийняв останній запис тривог."""
        return not self._sqlite_down and bool(getattr(self.db, "healthy", True))

    def _write_failed(self, e: Exception) -> None:
        """SQLite не пише (повний диск, файл тримає інша програма). Відкат: напівтранзакція не має лишитись на спільному
        зʼєднанні. Один рядок у лозі на аварію. Для PostgreSQL відкат і лог уже зробив GuardedDb."""
        if isinstance(e, StoreError):
            return
        with contextlib.suppress(sqlite3.Error):
            self.db.rollback()
        self.write_failures += 1
        if not self._sqlite_down:
            self._sqlite_down = True
            log.error("журнал не пишеться (%s): тривоги лишаються в памʼяті й будуть дописані, щойно запис відновиться", e)

    def _write_ok(self) -> None:
        if self._sqlite_down:
            self._sqlite_down = False
            log.warning("журнал знову пишеться")

    # --- роль резерв/лідер
    def adopt(self, db: Db, epoch: int) -> None:
        """Другий крок підвищення: переходить на сховище від open_leader_db і дописує тривоги, підняті без оренди."""
        old = self.db
        try:
            self._use(db)
            self._part()
            self._flush_pending()
        except BaseException:   # лишаємось резервом
            # спершу звільняємо сховище: покинута транзакція тримала б його замкненим, і повтор не вдався б
            for release in (db.rollback, db.close):
                with contextlib.suppress(*STORE_ERRORS):
                    release()
            try:
                self._use(old)
            except STORE_ERRORS:
                log.exception("повернення в резерв після невдалого підвищення пройшло не повністю")
            raise
        self.active, self.epoch = True, epoch
        old.close()
        self.restore()

    def _part(self) -> None:
        """Поки ми були резервом, чужий рядок упізнали або розглянули без нас: це не про нашу картку. Вона знову чекає запису,
        нерозглянута, і дістане власний інцидент."""
        for a in list(self._linked):
            row = self.db.execute("SELECT model, COALESCE(side,'unknown'), COALESCE(status,'new') FROM incidents WHERE id=?",
                                  (a["id"],)).fetchone()
            if row is None or (tuple(row[:2]) == (a["model"], a["side"]) and (row[2] == "new" or a["status"] != "new")):
                continue
            self._separate(a, 0)
            self.pending.append(a)

    def _separate(self, a: Alert, incident_id: int) -> None:
        self._linked = [x for x in self._linked if x is not a]
        a["id"], a["status"], a["reviewed_by"], a["reviewed_at"], a["review_note"] = incident_id, "new", None, None, None

    def _use(self, db: Db) -> None:
        self.db, self.audit = db, AuditLog(db, self.db_lock)
        if self.replay is not None:
            self.replay.rebind(db)

    def deactivate(self) -> None:
        if not self.active and self.epoch is None:
            return
        old = self.db
        self.active, self.epoch = False, None
        self._sqlite_down = self._unread = False   # тепер пишемо в памʼять
        try:
            self._use(open_db(":memory:"))
        finally:
            old.close()

    def fence(self) -> None:
        """Перевірка в транзакції запису, що йде далі. NotActiveError, якщо ми не лідер; FencedError (і перехід у резерв),
        якщо у файлі новіший epoch. Без HA (epoch None) нічого не робить."""
        if not self.active:
            raise NotActiveError("немає чинної оренди: запис і дії оператора заборонені")
        if self.epoch is None:
            return
        # PostgreSQL: FOR SHARE тримається до commit запису, що йде далі в тій самій транзакції. Перехоплення оренди підіймає
        # ha_epoch (UPDATE) і чекає завершення такого запису, тож між перевіркою й записом старий лідер не встигне пробитись.
        pg = self.db.dialect == "postgres"
        row = self.db.execute("SELECT epoch FROM ha_epoch WHERE id = 1 FOR SHARE" if pg else "SELECT epoch FROM ha_epoch").fetchone()
        if row is None or row[0] != self.epoch:
            if pg:
                self.db.rollback()
            stored = int(row[0]) if row else 0
            self.deactivate()
            raise FencedError(f"у файлі БД epoch {stored}, мій {self.epoch}: лідером став інший", stored=stored)

    def check(self) -> None:
        """Самостійна перевірка, без запису після неї."""
        self.fence()
        if self.epoch is not None and self.db.dialect == "postgres":
            self.db.rollback()   # не тримає FOR SHARE: блокування знімається одразу

    # --- тривоги
    def record_rf_changes(self, changes: list[RFChange]) -> None:
        """Після запису тривог, під db_lock. Досьє бачить лише підтверджені транзакції."""
        changes = [change for change in changes if change.claim()]
        if not changes:
            return
        try:
            self.fence()
        except (NotActiveError, FencedError, *STORE_ERRORS):
            log.warning("запис RF-подій недоступний", exc_info=True)
            return
        try:
            for change in changes:
                target = f"track={change.track_id} {change.previous} -> {change.current}"
                self.audit.append_locked(AuditEntry("system", "system", "rf_model_change", target, "ok", ""))
            self.db.commit()
        except Exception:
            self.db.rollback()
            log.exception("не вдалося записати зміни RF-моделей")
            return
        for change in changes:
            change.committed.set()

    def show(self, new_alerts: list[Alert]) -> None:
        """Тривоги в памʼяті (їх бачить дашборд) ще до запису: екран не чекає на сховище."""
        with self._alerts_lock:
            recent, still_open = _keep(new_alerts[::-1] + self.alerts, KEEP_RECENT)
            self.alerts = recent + still_open[:KEEP_OPEN]
            self._beyond += len(still_open[KEEP_OPEN:])

    def frame(self) -> dict[str, Any]:
        """Тривоги для екрана: найновіші, а за ними старіші нерозглянуті CRITICAL. Скільки їх не вмістилось, каже alerts_hidden."""
        recent, still_open = _keep(self.alerts, SHOW_RECENT)
        now = self._clock()
        older: list[Alert] = [{**a, "quiet": True} if now - a["ts"] > QUIET_AFTER_S else a for a in still_open[:SHOW_OPEN]]
        return {"alerts": recent + older, "alerts_hidden": max(0, len(still_open) - SHOW_OPEN) + self._beyond}

    def restore(self) -> None:
        """Після старту чи підвищення повертає на екран те, що є в журналі. Лише читає; збій читання роботі не заважає:
        наступний скан спробує знову (retry_pending)."""
        try:
            stored = self._stored_alerts()
            decided = self._decisions([a["id"] for a in self.alerts if a["id"]])
            since = self._clock() - RESTORE_S
            total = int(self.db.execute(f"SELECT count(*) FROM incidents WHERE ts >= ? AND {_OPEN}", (since,)).fetchone()[0])
            self._end_txn()
        except STORE_ERRORS as e:
            with contextlib.suppress(*STORE_ERRORS):
                self.db.rollback()
            if not self._unread:
                log.error("не вдалося повернути на екран тривоги з журналу (%s): вони лишаються в журналі, спробую знову", e)
            self._unread = True
            return
        self._unread = False
        now = self._clock()
        with self._alerts_lock:
            waiting = {id(a) for a in self.pending}   # ще чекають запису й номер отримають
            mine = [a for a in self.alerts if a["id"] or id(a) in waiting or now - a["ts"] <= NO_NUMBER_S]
            if len(mine) != len(self.alerts):
                log.warning("з екрана прибрано %d карток без номера: дописати їх у журнал уже не можна", len(self.alerts) - len(mine))
            for a in mine:
                if a["id"] in decided:   # рішення могли ухвалити на іншому вузлі, дивлячись на схожу ціль: див. _linked
                    if a["status"] != decided[a["id"]][0] and not any(x is a for x in self._linked):
                        self._linked.append(a)
                    a["status"], a["reviewed_by"], a["reviewed_at"], a["review_note"] = decided[a["id"]]
            have = {a["id"] for a in mine}
            merged = sorted(mine + [a for a in stored if a["id"] not in have], key=lambda a: a["ts"], reverse=True)
            recent, still_open = _keep(merged, KEEP_RECENT)
            self.alerts = recent + still_open[:KEEP_OPEN]
            held = sum(1 for a in self.alerts if a["id"] and a["ts"] >= since and a["level"] == "CRITICAL" and a["status"] == "new")
            self._beyond = max(0, total - held)

    def _stored_alerts(self) -> list[Alert]:
        since = self._clock() - RESTORE_S
        rows = {}
        for where, limit in (("", SHOW_RECENT), (f"AND {_OPEN}", KEEP_OPEN)):
            for r in self.db.execute(f"SELECT {_CARD} FROM incidents WHERE ts >= ? {where} ORDER BY id DESC LIMIT ?",
                                     (since, limit)).fetchall():
                rows[r[0]] = r
        return [{"id": r[0], "ts": r[1], "track_id": r[2], "level": r[3], "zone": r[4], "pos": [r[5], r[6], r[7]], "speed": r[8],
                 "sensors": r[9].split(",") if r[9] else [], "model": r[10], "model_name": r[11], "side": r[12], "status": r[13],
                 "reviewed_by": r[14], "reviewed_at": r[15], "review_note": r[16], "restored": True} for r in rows.values()]

    def _decisions(self, ids: list[int]) -> dict[int, tuple[Any, ...]]:
        if not ids:
            return {}
        rows = self.db.execute("SELECT id, COALESCE(status,'new'), reviewed_by, reviewed_at, review_note FROM incidents "
                               f"WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()
        return {r[0]: tuple(r[1:]) for r in rows}

    def record(self, new_alerts: list[Alert]) -> None:
        """Записує нові тривоги (кожній ставить id); якщо писати не можна, лишає їх у pending."""
        if self._sqlite_down and self.pending:   # дописати попередні в цьому ж скані щойно не вдалося: удруге не чекаємо
            self.stash(new_alerts)
            return
        try:
            self.fence()   # без HA це no-op; з HA: чинна ли ще наша оренда (інакше тривога йде в pending)
        except (NotActiveError, FencedError):
            self.stash(new_alerts)
        except STORE_ERRORS as e:   # сховище недоступне, тривога лишається в памʼяті й pending
            self._write_failed(e)
            self.stash(new_alerts)
        else:
            try:
                ids = [self._insert_incident(a) for a in new_alerts]
                self.db.commit()
            except STORE_ERRORS as e:   # PostgreSQL: commit міг дійти без відповіді, тому дедуплікація при дописуванні
                self._write_failed(e)
                self.stash(new_alerts)
            else:   # номер на екрані лише після commit: поки запис чекає, рішення по тривозі ще неможливе
                for a, rid in zip(new_alerts, ids, strict=True):
                    a["id"] = rid
                self._write_ok()

    def stash(self, alerts: list[Alert]) -> None:
        self.pending.extend(alerts)
        if len(self.pending) > MAX_PENDING and not self.active:   # застарі все одно не допишуться: місця свіжим не займають
            self.pending[:] = [a for a in self.pending if self._writable(a)]
        if len(self.pending) > MAX_PENDING:
            log.error("тривог без запису понад %d, найстаріші відкинуто з журналу, спершу WARNING", MAX_PENDING)
            extra = len(self.pending) - MAX_PENDING
            drop = {id(a) for a in sorted(self.pending, key=lambda a: a["level"] == "CRITICAL")[:extra]}
            self.pending[:] = [a for a in self.pending if id(a) not in drop]

    def _writable(self, a: Alert) -> bool:
        """Чи не застара тривога, щоб дописати її при підвищенні."""
        return self._clock() - a["ts"] <= (RESTORE_S if a["level"] == "CRITICAL" else MAX_PENDING_AGE_S)

    def retry_pending(self) -> None:
        """Лідер із чинною орендою, чиї тривоги не записались (сховище лежало): дописуємо, щойно воно відповідає.
        Поки ми активні, у pending лише наші власні невдачі. Помилка SQLite точна: незаписане не записане;
        StoreError ні: відповідь на commit могла загубитись, тож тоді звіряємо з журналом."""
        if self._unread and self.active:
            self.restore()
        if not self.pending or not self.active:
            return
        try:
            self.fence()
            self._flush_pending(surely_unwritten=self._sqlite_down)
        except (NotActiveError, FencedError):
            pass   # нас відсікли: pending допишеться при наступному підвищенні
        except STORE_ERRORS as e:
            self._write_failed(e)   # досі лежить

    def _flush_pending(self, *, surely_unwritten: bool = False) -> None:
        """self.db уже справжня. Дописує тривоги, підняті без оренди, але не ті, що попередній лідер уже записав
        (резерв бачив ті самі події, тож його pending повний копій): тривога збігається з рядком журналу, якщо зона, рівень, час
        (±DEDUP_WINDOW_S) і місце ті самі, а рішення ще нема (див. _match); інакше тривога пишеться окремо.
        Дуже старі відкидаються: WARNING за годину, CRITICAL за добу.
        surely_unwritten: копій у журналі бути не може, тож пишемо всі: схожа тривога поруч це інша ціль, а вік не важить."""
        fresh = sorted((a for a in self.pending if surely_unwritten or self._writable(a)), key=lambda a: a["ts"])
        if len(fresh) != len(self.pending):
            log.warning("HA: %d тривог без запису застарі, не дописую", len(self.pending) - len(fresh))
        found: dict[int, int] = {}
        if fresh and not surely_unwritten:
            taken = {a["id"] for a in self.alerts if not a.get("restored")}   # рядки інших наших тривог: ця серед них не може бути
            known = [Known(*r) for r in self.db.execute(
                "SELECT id, zone, level, ts, track_id, x, y, z, model, COALESCE(side,'unknown') FROM incidents "
                "WHERE ts >= ? AND COALESCE(status,'new') = 'new'", (fresh[0]["ts"] - DEDUP_WINDOW_S,)).fetchall()]
            found = _match(fresh, [r for r in known if r.id not in taken])
        ids: list[tuple[Alert, int]] = []
        written = 0
        for i, a in enumerate(fresh):
            if i in found:
                ids.append((a, found[i]))   # на екрані ця тривога звʼязується з уже наявним інцидентом
            else:
                ids.append((a, self._insert_incident(a, failover=not surely_unwritten)))
                written += 1
        if written:
            self.db.commit()
            log.warning("дописано %d тривог, піднятих без чинної оренди або під час збою сховища", written)
        else:
            self._end_txn()
        for a, rid in ids:   # лише після commit: номер невдалої транзакції міг би дістатись іншій тривозі
            a["id"] = rid
        shown = {id(a) for a in self.alerts}
        self._linked = [a for a in self._linked if id(a) in shown] + [fresh[i] for i in found]
        self.pending.clear()
        self._write_ok()

    def _insert_incident(self, a: Alert, *, failover: bool = False) -> int:
        return self.db.insert_id("INSERT INTO incidents (ts, track_id, level, zone, x, y, z, speed, sensors,"
                                 " model, model_name, side, status, failover) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'new',?)",
                                 (a["ts"], a["track_id"], a["level"], a["zone"], *a["pos"], a["speed"], ",".join(a["sensors"]),
                                  a["model"], a["model_name"], a["side"], 1 if failover else None))

    def backfill_models(self, named: Container[int], identity: Callable[[int], Mapping[str, Any]]) -> None:
        """Тривога піднімається, щойно ціль зайшла в зону, а RF-датчик може назвати модель пізніше. Без цього тривога лишалась би
        без моделі назавжди: на екрані мітку брали б з живого треку (зникає разом із ним), а журнал, аудит і AI-асистент
        не мали б її взагалі. Дописуємо лише порожнє: назване раніше (і рішення оператора) не міняємо.
        Тривога без запису (pending) отримує модель лише в памʼяті й піде в журнал уже з нею. Якщо запис у журнал зараз
        неможливий (не лідер, інший epoch, сховище лежить), тривога лишається без моделі, спроба повториться в наступному скані.
        Картка, привʼязана до чужого рядка (_linked), дістає власний, нерозглянутий інцидент: чужу ціль її моделлю не називаємо.
        Так само, коли в журналі по рядку є рішення, якого картка не знає: журнал міг не прочитатись при підвищенні.
        named: номери треків, про модель яких щось відомо; identity: що саме відомо."""
        todo = {id(a): a for a in (*self.alerts, *self.pending)
                if a["model"] is None and a["track_id"] in named and not a.get("restored")}
        found = [(a, ident) for a in todo.values() if (ident := identity(a["track_id"]))["model"] is not None]
        if not found:
            return
        stored = [(a, i) for a, i in found if a["id"] > 0]
        apart: list[tuple[Alert, int]] = []
        if stored:
            try:
                self.fence()
                linked = {id(a) for a in self._linked}
                decided = self._decisions([a["id"] for a, _ in stored])
                for a, i in stored:
                    ours = (a["status"], a["reviewed_by"], a["reviewed_at"])
                    if id(a) in linked or decided.get(a["id"], ours)[:3] != ours:
                        own: Alert = {**a, "model": i["model"], "model_name": i["model_name"], "side": i["side"]}
                        apart.append((a, self._insert_incident(own, failover=True)))
                        continue
                    self.db.execute("UPDATE incidents SET model=?, model_name=?, side=? WHERE id=? AND model IS NULL",
                                    (i["model"], i["model_name"], i["side"], a["id"]))
                self.db.commit()
            except (NotActiveError, FencedError, *STORE_ERRORS):
                with contextlib.suppress(sqlite3.Error, StoreError):
                    self.db.rollback()
                found, apart = [(a, i) for a, i in found if a["id"] == 0], []
            finally:
                self._end_txn()
        for a, i in found:
            a["model"], a["model_name"], a["side"] = i["model"], i["model_name"], i["side"]
        for a, rid in apart:
            log.info("ціль упізнано: замість спільного інциденту %d у неї власний %d", a["id"], rid)
            self._separate(a, rid)
        if apart:
            self.restore()   # картки інцидентів, із якими розійшлись

    # --- рішення оператора
    def review(self, incident_id: int, status: str, by: str, note: str | None,
               audit: AuditEntry | None) -> dict[str, Any] | None:
        """Див. Engine.review_incident."""
        if status not in VALID_REVIEW_STATUSES:
            raise ValueError(f"недопустимий статус: {status}")
        clean = (note or "").strip()[:MAX_REVIEW_NOTE] or None
        self.fence()
        try:   # finally знімає FOR SHARE на ha_epoch на КОЖНОМУ виході: інакше перехоплення оренди зависло б
            if self.db.execute("SELECT 1 FROM incidents WHERE id=?", (incident_id,)).fetchone() is None:
                return None
            ts = self._clock()
            try:
                self.db.execute("INSERT INTO incident_reviews (incident_id, status, by, ts, note) VALUES (?,?,?,?,?)",
                                (incident_id, status, by, ts, clean))
                self.db.execute("UPDATE incidents SET status=?, reviewed_by=?, reviewed_at=?, review_note=? WHERE id=?",
                                (status, by, ts, clean, incident_id))
                if audit is not None:
                    self.audit.append_locked(audit)
                self.db.commit()
            except Exception as e:   # не лише sqlite: збій запису журналу не має лишити напівтранзакцію на спільному зʼєднанні
                with contextlib.suppress(sqlite3.Error, StoreError):
                    self.db.rollback()
                if audit is None:
                    raise
                raise AuditError(f"рішення не записано, журнал дій недоступний: {e}") from e
            for a in self.alerts:
                if a["id"] == incident_id:
                    a["status"], a["reviewed_by"], a["reviewed_at"], a["review_note"] = status, by, ts, clean
            if self._beyond:   # рішення звільнило місце: добираємо з журналу те, що не вмістилось у памʼять
                self.restore()
            cur = self.db.execute("SELECT * FROM incidents WHERE id=?", (incident_id,))
            cols = [c[0] for c in cur.description]
            return dict(zip(cols, cur.fetchone(), strict=True))
        finally:
            self._end_txn()

    def stats(self, since_ts: float | None) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT zone, COALESCE(status,'new'), count(*) FROM incidents WHERE ts >= ? "
                               "GROUP BY zone, COALESCE(status,'new') ORDER BY zone, 2",
                               (since_ts if since_ts is not None else float("-inf"),)).fetchall()
        self._end_txn()
        return [{"zone": z, "status": st, "count": n} for z, st, n in rows]

    def _end_txn(self) -> None:
        """PostgreSQL: закриває транзакцію, що лишилась відкритою (читання після commit, вихід без запису): знімає FOR SHARE і знімок.
        SQLite: нічого (його поведінка не змінюється)."""
        if self.db.dialect == "postgres":
            with contextlib.suppress(StoreError):
                self.db.rollback()
