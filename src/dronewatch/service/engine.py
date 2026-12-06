"""Ядро сервісу: приймає події датчиків, веде треки, оцінює загрози, пише інциденти.

Формат події (однаковий для будь-якого джерела: HTTP, WebSocket, у майбутньому MQTT):
    {"sensor_id": "radar1", "ts": 1760000000.5,
     "azimuth_deg": 212.0,           # компасний пеленг: від півночі за годинниковою стрілкою
     "range_m": 640.0,               # лише для радара
     "elevation_deg": 4.5}           # лише для радара

Heartbeat (рекомендовано): {"sensor_id": "radar1", "heartbeat": true}. Датчик шле його кожен скан, навіть коли нічого
не бачить. Без нього «порожнє небо» і «датчик помер» не відрізнити, тож тиша довше за sensor_timeout_s
вважається відмовою (безпечний бік: тривоги без цього датчика лишаються, а не зникають).
"""
import contextlib
import logging
import math
import sqlite3
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, TypedDict

import numpy as np

from dronewatch.fusion.models import Floats, Sensor
from dronewatch.fusion.tracker import MAX_MISSES, MERGE_DIST, RADAR_MISS_LIMIT, Track, Tracker
from dronewatch.service.audit import AuditEntry, AuditError, AuditLog
from dronewatch.service.auth import SensorAuth
from dronewatch.service.catalog import DRONES, UNKNOWN_MODEL, describe
from dronewatch.service.forecast import (
    EDGE_FRACTION,
    LOST_KEEP_S,
    TURN_WINDOW_S,
    forecast,
    loss_reason,
    search_area,
    turn_offset,
    turn_rate,
)
from dronewatch.service.ha import FencedError, NotActiveError
from dronewatch.service.replay import SIDE_CODE, ReplayOptions, ReplayRecorder
from dronewatch.service.schema import ensure_schema
from dronewatch.service.store import Db, GuardedDb, SqliteStore, Store, StoreError
from dronewatch.service.terrain import GroundFrame, Terrain

log = logging.getLogger("dronewatch.engine")
Level = Literal["NONE", "WARNING", "CRITICAL"]
SensorState = Literal["OK", "WAITING", "LOST"]
LEVELS: dict[Level, int] = {"NONE": 0, "WARNING": 1, "CRITICAL": 2}
STALE_S = 2.0          # події старші за це відкидаються; події з майбутнього (розбіжність годинників) теж, понад цей допуск
IDENT_GATE = math.radians(15)    # RF-ідентифікація привʼязується до треку, якщо пеленг збігається з ним у межах цього кута
IDENT_AMBIGUITY = math.radians(4)   # два треки майже на одному пеленгу: невідомо, чия це модель, тож ідентифікацію не чіпаємо
MAX_IDENTS_PER_SCAN = 500
DIVE_VZ = 4.0                    # м/с: так швидко має знижуватись ціль, щоб це вважалось пікіруванням, а не шумом висоти
DIVE_ANGLE = math.radians(10)    # і кут пікірування не менший за цей (відносно горизонту)
DIVE_SCANS = 5                   # стільки сканів поспіль (шум одного скану не рахується)
DIVE_DROP_M = 20.0               # і за вікно нижче висота справді впала щонайменше на стільки метрів (оцінка швидкості сама по собі шумить)
DIVE_WINDOW_S = 4.0
IMPACT_FLOOR_M = 16.0            # м: мінімальний запас кола точки падіння, підібраний на піке симулятора (див. _impact)
DIVE_RADAR_S = 1.5                # трек має мати радарне підтвердження не старіше за стільки секунд
ALT_RADAR_S = 5.0                 # висота показується як виміряна, поки останній радарний вимір не старший за це (інакше UI: «—»)
DIVE_MIN_AGE_S = 6.0             # трек молодший за це не оцінюємо: у щойно створеного треку швидкість ще не зійшлась і стрибає
MAX_MODEL_LEN = 40
DEFAULT_ORIGIN = (48.8584, 2.2945)   # Ейфелева вежа: куди на карті світу ставимо (0, 0) системи координат
RANGE_SLACK = 1.5      # радар може трохи перебрати max_range (шум, повільне згасання), але не вдвічі
OK, WAITING, LOST = "OK", "WAITING", "LOST"   # стан здоровʼя датчика
Measurement = tuple[str, Floats, float]        # (датчик, вимірювання у внутрішньому форматі трекера, його ts)


VALID_REVIEW_STATUSES: tuple[str, ...] = ("new", "confirmed", "dismissed")
MAX_REVIEW_NOTE = 500
MAX_PENDING_AGE_S = 3600.0   # тривога без запису старша за це при підвищенні не дописується (на екрані вона давно була)
DEDUP_WINDOW_S = 10.0   # той самий інцидент у лідера й резерву: та сама зона й рівень, час у межах стільки секунд
MAX_PENDING = 200   # тривог, піднятих без чинної оренди, що чекають запису (найновіші)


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


class SensorStatus(TypedDict):
    id: str
    label: str
    state: SensorState
    age_s: float | None


@dataclass(frozen=True, slots=True)
class IngestResult:
    """accepted: прийняті детекції й heartbeat; rejected: усе відхилене (невалідне, понад стелю, без ключа);
    unauthorized: частина rejected."""
    accepted: int
    rejected: int
    unauthorized: int
    relay: list[dict[str, Any]] = field(default_factory=list)   # події, що пройшли автентифікацію, БЕЗ ключа (для релея в резерв)


@dataclass(slots=True)
class _Screened:
    """Підсумок перевірки пакета подій (без замка): що можна класти в буфер і що відхилено та чому."""
    beats: list[str] = field(default_factory=list)
    parsed: list[Measurement] = field(default_factory=list)
    idents: dict[int, str] = field(default_factory=dict)   # індекс у parsed -> ключ моделі (гине разом зі своїм вимірюванням)
    invalid: int = 0
    dropped: int = 0
    denied: int = 0
    relay: list[dict[str, Any]] = field(default_factory=list)


def compass_to_math(deg: float) -> float:
    return math.radians(90.0 - deg)


def math_to_compass(rad: float) -> float:
    return (90.0 - math.degrees(rad)) % 360.0


@dataclass(eq=False)
class Zone:
    name: str
    radius: float
    level: Level
    center: Any = (0.0, 0.0)   # приймає кортеж чи масив; зберігається як масив

    def __post_init__(self) -> None:
        self.center = np.asarray(self.center, float)

    def contains(self, pos: Floats) -> bool:
        return bool(np.linalg.norm(pos[:2] - self.center) <= self.radius)

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "radius": self.radius, "level": self.level, "center": self.center.tolist()}


def _open_db(target: "str | Store") -> Db:
    """Відкриває сховище (шлях до файлу SQLite чи Store) і створює/мігрує таблиці рушія."""
    store = SqliteStore(target) if isinstance(target, str) else target
    db = store.connect()
    try:
        ensure_schema(db)
    except BaseException:
        db.close()
        raise
    return GuardedDb(store, db) if store.kind == "postgres" else db


class Engine:
    def __init__(self, sensors: Iterable[Sensor], zones: list[Zone], db_path: str = ":memory:", scan_dt: float = 0.5,
                 min_age_s: float = 5.0, require_radar: bool = True, max_coast: int = 2, sensor_timeout_s: float = 5.0,
                 clock: Callable[[], float] = time.time, max_events_per_sensor: int = 150, max_tracks: int = 200,
                 auth: SensorAuth | None = None, origin: tuple[float, float] = DEFAULT_ORIGIN,
                 replay: ReplayOptions | None = None, standby: bool = False,
                 terrain: Terrain | None = None, terrain_error: str | None = None) -> None:
        # min_age_s: тривога лише для треку, підтвердженого щонайменше стільки секунд (відсів короткоживучих хибних)
        # require_radar: у зоні радара тривога лише з радарним підтвердженням; max_coast: скільки сканів без детекцій трек ще «живий»
        self.min_age_s, self.require_radar, self.max_coast = min_age_s, require_radar, max_coast
        self.sensor_timeout_s, self.clock = sensor_timeout_s, clock   # clock підміняється в тестах
        self.origin = origin   # (lat, lon) точки (0, 0): лише для показу на карті, фільтр працює в метрах
        self.auth = auth   # SensorAuth або None (автентифікація вимкнена: демо, довірена мережа)
        # Стелі проти потопу подій: понад них події відкидаються й рахуються, але скан лишається в межах бюджету часу.
        self.max_events_per_sensor, self.max_tracks = max_events_per_sensor, max_tracks
        sensors = list(sensors)
        self.sensors: dict[str, Sensor] = {s.name: s for s in sensors}
        self.zones = zones
        self.scan_dt = scan_dt
        self._terrain = terrain
        self._terrain_load_error = terrain_error   # файл рельєфу задано, але він не прочитався (причину знає app)
        self.terrain_error: str | None = None      # чому рельєф не враховано, хоч мав би; дашборд показує це банером
        self.ground: GroundFrame | None = None   # None: земля пласка (файлу рельєфу немає чи він не покриває розстановку)
        self.tracker = self._build_tracker(sensors)
        self.t0 = self.started = self.clock()
        self.layout_rev = 0   # зростає при кожній зміні розстановки: дашборд за ним помічає, що конфіг застарів
        self.since: dict[str, float] = {}   # sensor_id -> коли датчик додано (для тих, що додані після старту)
        self.last_seen: dict[str, float] = {}   # sensor_id -> час, коли від датчика востаннє щось прийшло (подія або heartbeat)
        self.heard: set[str] = set()            # датчики, що озивалися з попереднього скану
        self.buffer: list[Measurement] = []
        self.buf_count: Counter[str] = Counter()   # подій у буфері від кожного датчика (для стелі)
        self.ident_buffer: list[tuple[str, float, str]] = []
        # track_id -> датчик -> голоси за модель. Один датчик дає один голос на трек за скан, а ключі моделей обмежені каталогом,
        # тож памʼять тут обмежена числом треків x датчиків x розміром каталогу
        self.idents: dict[int, dict[str, Counter[str]]] = {}
        self.dive_scans: dict[int, int] = {}   # track_id -> скільки сканів поспіль ціль пікірує
        self.z_hist: dict[int, deque[tuple[float, float]]] = {}   # track_id -> (час, висота) за останні секунди
        self.v_hist: dict[int, deque[tuple[float, float, float]]] = {}   # track_id -> (час, vx, vy): чи ціль повертає
        self.snaps: dict[int, dict[str, Any]] = {}   # track_id -> останній відомий стан підтвердженої цілі (для розбору зникнення)
        self.lost: dict[int, dict[str, Any]] = {}    # track_id -> запис про зниклу ціль (показуємо LOST_KEEP_S секунд)
        # Один замок на весь змінюваний стан: його беруть і HTTP-потоки (ingest, state), і потік MQTT, і цикл сканів.
        self.lock = threading.Lock()
        self.max_level: dict[int, Level] = {}   # track_id -> найвищий рівень, що вже дав тривогу
        self.alerts: list[Alert] = []           # в памʼяті останні; повний журнал у SQLite
        self.stats: dict[str, int] = dict.fromkeys(
            ("events_in", "events_rejected", "events_unauthorized", "events_dropped", "heartbeats", "scans",
             "scan_errors", "tracks_capped", "bearings_truncated"), 0)
        self.calibration: dict[str, Any] = {"done": False, "note": "не виконано"}
        # HA: резерв працює на :memory:, тож його побічні ефекти нешкідливі; справжній файл відкриває activate()
        self.active = not standby
        self.epoch: int | None = None
        self.pending: list[Alert] = []   # тривоги, підняті без чинної оренди: записуються при підвищенні (failover=1)
        self.db = _open_db(":memory:" if standby else db_path)
        self._replay_opts = replay
        self.replay = ReplayRecorder(self.db, replay) if replay is not None else None   # None: відтворення вимкнено
        self.audit = AuditLog(self.db, self.lock)   # той самий файл БД; append бере self.lock, тож під замком лише append_locked

    # --- HA: роль резерв/лідер
    def activate(self, target: "str | Store", epoch: int) -> None:
        """Стає лідером: відкриває справжній файл БД, захоплює запобіжник epoch у самому файлі (FencedError, якщо там уже новіший),
        дописує тривоги, підняті без оренди (failover=1). Той самий epoch удруге дозволений: лідер, що повернувся до Redis."""
        db = _open_db(target)
        try:
            self._claim_epoch(db, epoch)
        except BaseException:
            db.close()
            raise
        with self.lock:
            old = self.db
            self.db, self.audit = db, AuditLog(db, self.lock)
            if self.replay is not None:
                self.replay.rebind(db)
            self._flush_pending()
            self.active, self.epoch = True, epoch
            old.close()

    @staticmethod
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

    def deactivate(self) -> None:
        """Більше не лідер: назад на :memory:. Тривоги далі йдуть у pending і показуються, але нічого не пишеться у файл."""
        with self.lock:
            self._deactivate_locked()

    def _deactivate_locked(self) -> None:
        if not self.active and self.epoch is None:
            return
        old = self.db
        self.db = _open_db(":memory:")
        self.audit = AuditLog(self.db, self.lock)
        if self.replay is not None:
            self.replay.rebind(self.db)
        self.active, self.epoch = False, None
        old.close()

    def fence(self) -> None:
        """Перевірка перед записом: чинна ли ще наша епоха у файлі. NotActiveError, якщо ми не лідер; FencedError (і перехід у
        резерв), якщо у файлі новіший epoch. Без HA (epoch None) нічого не робить."""
        with self.lock:
            self._fence_locked()
            if self.epoch is not None and self.db.dialect == "postgres":
                self.db.rollback()   # самостійна перевірка не тримає FOR SHARE: блокування знімається одразу

    def _fence_locked(self) -> None:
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
            self._deactivate_locked()
            raise FencedError(f"у файлі БД epoch {stored}, мій {self.epoch}: лідером став інший", stored=stored)

    def _flush_pending(self) -> None:
        """Під self.lock, self.db уже справжня. Дописує тривоги, підняті без оренди, але не ті, що попередній лідер уже записав
        (резерв бачив ті самі події, тож його pending повний копій): тривога збігається з рядком журналу, якщо зона, рівень і час
        (±DEDUP_WINDOW_S) ті самі; кожен рядок журналу «гасить» не більше однієї тривоги. Дуже старі відкидаються."""
        now = self.clock()
        fresh = [a for a in self.pending if now - a["ts"] <= MAX_PENDING_AGE_S]
        if len(fresh) != len(self.pending):
            log.warning("HA: %d тривог без запису старші за %.0f с, не дописую", len(self.pending) - len(fresh), MAX_PENDING_AGE_S)
        known = self.db.execute("SELECT id, zone, level, ts FROM incidents WHERE ts >= ?",
                                (min((a["ts"] for a in fresh), default=0.0) - DEDUP_WINDOW_S,)).fetchall()
        written = 0
        for a in sorted(fresh, key=lambda x: x["ts"]):
            hit = next((r for r in known if r[1] == a["zone"] and r[2] == a["level"] and abs(r[3] - a["ts"]) <= DEDUP_WINDOW_S), None)
            if hit is not None:
                known.remove(hit)
                a["id"] = hit[0]   # на екрані ця тривога звʼязується з уже наявним інцидентом
            else:
                a["id"] = self._insert_incident(a, failover=True)
                written += 1
        if written:
            self.db.commit()
            log.warning("HA: дописано %d тривог, піднятих без чинної оренди", written)
        else:
            self._end_txn()
        self.pending.clear()

    def _stash_pending(self, alerts: list[Alert]) -> None:
        self.pending.extend(alerts)
        if len(self.pending) > MAX_PENDING:
            log.error("HA: тривог без запису понад %d, найстаріші відкинуто з журналу (на екрані вони є)", MAX_PENDING)
            del self.pending[:-MAX_PENDING]

    def _insert_incident(self, a: Alert, *, failover: bool = False) -> int:
        return self.db.insert_id("INSERT INTO incidents (ts, track_id, level, zone, x, y, z, speed, sensors,"
                                 " model, model_name, side, status, failover) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'new',?)",
                                 (a["ts"], a["track_id"], a["level"], a["zone"], *a["pos"], a["speed"], ",".join(a["sensors"]),
                                  a["model"], a["model_name"], a["side"], 1 if failover else None))

    # --- вхід
    def reset(self) -> None:
        """Новий сеанс трекінгу (журнал інцидентів лишається)."""
        with self.lock:
            self._reset_locked()

    def _reset_locked(self) -> None:
        # номери треків тягнемо далі: тривоги в списку й журналі не мають злитися з новою ціллю під тим самим номером
        self.tracker = self._build_tracker(list(self.sensors.values()), first_id=self.tracker.next_id)
        self.buffer.clear()
        self.buf_count.clear()
        self.ident_buffer.clear()
        self.idents.clear()
        self.dive_scans.clear()
        self.z_hist.clear()
        self.v_hist.clear()
        self.snaps.clear()   # новий сеанс: старі треки зникли не самі, а скинуті, тож «втрачених» з них не буде
        self.lost.clear()
        self.max_level.clear()
        if self.replay is not None:
            try:
                self.replay.flush()
            except Exception:
                log.exception("не вдалося дописати запис відтворення перед скиданням")
        self.t0 = self.clock()

    def _build_tracker(self, sensors: list[Sensor], first_id: int = 1) -> Tracker:
        """Трекер у спільній системі висот, якщо рельєф покриває (0, 0) і всі датчики; інакше пласка земля й ERROR у лозі:
        змішувати підняті й непідняті датчики не можна."""
        self.ground = None
        self.terrain_error = self._terrain_load_error
        if self._terrain is not None:
            try:
                ground = GroundFrame(self._terrain)
                sensors = ground.lift(sensors)
                self.ground = ground
            except ValueError as e:
                self.terrain_error = str(e)
                log.error("рельєф у трекері вимкнено, земля вважається пласкою: %s", e)
        return Tracker(sensors, max_tracks=self.max_tracks, first_id=first_id,
                       ground=None if self.ground is None else self.ground.height)

    # --- висоти: у трекері z від землі в (0, 0), назовні віддаємо висоту над землею під ціллю
    def _agl(self, x: Floats) -> tuple[float, bool]:
        """(висота над землею, чи відома земля під ціллю). Поза файлом рельєфу повертає z трекера й False."""
        z = float(x[2])
        if self.ground is None:
            return z, True
        ground = self.ground.height(float(x[0]), float(x[1]))
        return (z, False) if math.isnan(ground) else (z - ground, True)

    def _time_to_ground(self, x: Floats) -> float | None:
        """Секунди до землі за поточної швидкості; None, якщо ціль не знижується або це невідомо."""
        if x[5] >= -0.5:
            return None
        if self.ground is not None:
            return self.ground.impact_time(x)
        return float(x[2]) / -float(x[5]) if x[2] > 0 else None

    def _impact(self, x: Floats, P: Floats, ttg: float,
                history: Sequence[tuple[float, float, float]] = ()) -> dict[str, Any]:
        """Куди впаде ціль, якщо збереже курс і швидкість зниження ttg секунд. r: розкид прогнозу руху (похибка треку плюс
        помірний маневр), до якого квадратично додано IMPACT_FLOOR_M. Без запасу біля землі в коло потрапляло лише близько
        половини падінь: фільтр там певний себе, а піке не завжди пряме. Запас підібрано, щоб на піке симулятора (прямих,
        дедалі крутіших, із поворотом разом) у колі було близько 68 %; на справжніх дронах це не перевірено.
        Якщо за history (час, vx, vy) ціль повертає, точка лишається на прямій, а коло квадратично ширшає на відстань до
        точки, куди вона потрапила б, крутячи далі. Саму точку по дузі не рухаємо: коли поворот кінчається, це бреше гірше.
        near_edge: межа якоїсь зони ближче за r, тож назва зони непевна.
        Лише підказка операторові: на тривоги й рівень цілі не впливає."""
        p = forecast(x, P, horizons=(ttg,))[0]
        bend = turn_offset(float(x[3]), float(x[4]), turn_rate(history), ttg)
        r = round(math.hypot(p["r"], IMPACT_FLOOR_M, bend), 1)
        point = np.array([x[0] + x[3] * ttg, x[1] + x[4] * ttg])
        zone = self._highest_zone(point)
        return {"x": round(float(point[0]), 1), "y": round(float(point[1]), 1), "r": r,
                "zone": None if zone is None else zone.name,
                "near_edge": any(abs(float(np.linalg.norm(point - z.center)) - z.radius) <= r for z in self.zones)}

    def set_sensors(self, sensors: Iterable[Sensor], zones: list[Zone] | None = None) -> None:
        """Нова розстановка датчиків (демо), за потреби разом із новими зонами. Старі треки й рівні тривог втрачають сенс,
        тож це ще й новий сеанс трекінгу. Датчик, якого щойно додали, «очікується», а не «втрачений»:
        відлік його мовчання йде від моменту додавання."""
        sensors = list(sensors)
        with self.lock:
            if zones is not None:
                self.zones = zones
            now = self.clock()
            self.sensors = {s.name: s for s in sensors}   # підміна цілим словником: _screen читає його поза замком
            self.since = {s.name: self.since.get(s.name, now) for s in sensors}
            self.last_seen = {k: v for k, v in self.last_seen.items() if k in self.sensors}
            self.heard &= set(self.sensors)
            self.layout_rev += 1
            self._reset_locked()

    def count(self, key: str, n: int = 1) -> None:
        """Потокобезпечний лічильник: `stats[k] += n` із кількох потоків (HTTP, MQTT) губить приріст."""
        with self.lock:
            self.stats[key] += n

    def ingest(self, events: Iterable[Mapping[str, Any]]) -> tuple[int, int]:
        """Те саме, що ingest_detailed, але повертає (прийнято, відхилено): для старих викликів і тестів."""
        r = self.ingest_detailed(events)
        return r.accepted, r.rejected

    def ingest_detailed(self, events: Iterable[Mapping[str, Any]], *, trusted: bool = False) -> IngestResult:
        """Автентифікує, валідує події й кладе у буфер до наступного скану.
        Автентифікація тут, в одному місці, для всіх джерел (HTTP, MQTT): подія без чинного ключа свого датчика
        відкидається ДО будь-чого іншого й не зараховується навіть як heartbeat. Ключ лежить у event["key"] і в буфер не потрапляє.
        Відхилені = невалідні + відкинуті стелею + без ключа (окремо вони в stats).
        Перевірка йде поза замком (`_screen`), у буфер і лічильники пакет потрапляє одним захопленням замка (`_commit`).
        trusted=True лише для подій, які вже автентифікував лідер (релей у резерв): ключ не перевіряється, решта перевірок та сама."""
        now = self.clock()
        return self._commit(self._screen(events, now, trusted), now)

    def _screen(self, events: Iterable[Mapping[str, Any]], now: float, trusted: bool = False) -> _Screened:
        out = _Screened()
        taken: Counter[str] = Counter()   # підказка без замка: не валідуємо більше за стелю від одного датчика в пакеті
        for e in events:
            sid = e.get("sensor_id")
            if not isinstance(sid, str):   # з MQTT може прийти що завгодно, зокрема нехешований список: це не повинно валити ingest
                out.invalid += 1
                continue
            if not trusted and self.auth is not None and not self.auth.verify(sid, e.get("key")):
                out.denied += 1
                continue
            out.relay.append({k: v for k, v in e.items() if k != "key"})   # пройшла автентифікацію: можна дзеркалити в резерв
            if e.get("heartbeat"):
                if sid in self.sensors:
                    out.beats.append(sid)
                else:
                    out.invalid += 1
            elif taken[sid] >= self.max_events_per_sensor:
                out.dropped += 1
            elif (z := self._to_internal(sid, e, now)) is None:
                out.invalid += 1
            else:
                taken[sid] += 1
                out.parsed.append(z)
                model = e.get("drone_model")
                # лише RF-датчик розпізнає протокол дрона; модель від радара чи мікрофона ігноруємо, а не довіряємо
                if isinstance(model, str) and 0 < len(model) <= MAX_MODEL_LEN and self.sensors[sid].label == "rf":
                    out.idents[len(out.parsed) - 1] = model if model in DRONES else UNKNOWN_MODEL
        return out

    def _commit(self, screened: _Screened, now: float) -> IngestResult:
        dropped, accepted = screened.dropped, 0
        with self.lock:
            for sid in screened.beats:
                self._mark(sid, now)
            for i, z in enumerate(screened.parsed):
                if self.buf_count[z[0]] >= self.max_events_per_sensor:   # остаточна перевірка: буфер спільний між потоками
                    dropped += 1
                    continue
                self.buf_count[z[0]] += 1
                self.buffer.append(z)
                model = screened.idents.get(i)
                # лише для прийнятого вимірювання, тобто під тією ж стелею датчика
                if model is not None and len(self.ident_buffer) < MAX_IDENTS_PER_SCAN:
                    self.ident_buffer.append((z[0], float(z[1][0]), model))
                self._mark(z[0], now)
                accepted += 1
            self.stats["events_in"] += accepted
            self.stats["heartbeats"] += len(screened.beats)
            self.stats["events_rejected"] += screened.invalid
            self.stats["events_dropped"] += dropped
            self.stats["events_unauthorized"] += screened.denied
        return IngestResult(accepted + len(screened.beats), screened.invalid + dropped + screened.denied, screened.denied,
                            screened.relay)

    def _mark(self, sensor_id: str, now: float) -> None:
        """Датчик озвався. Викликати лише під self.lock."""
        self.last_seen[sensor_id] = now
        self.heard.add(sensor_id)

    def _to_internal(self, sensor_id: str, e: Mapping[str, Any], now: float) -> Measurement | None:
        """Подія -> (датчик, вимірювання) або None. Вхід недовірений (HTTP, MQTT): NaN/Infinity у JSON, нефізичні значення
        й мітки часу з майбутнього відхиляються тут, а не доходять до фільтра (один NaN робив трек з NaN у стані)."""
        s = self.sensors.get(sensor_id)
        if s is None:
            return None
        try:
            ts, az_deg = float(e["ts"]), float(e["azimuth_deg"])
            if not (math.isfinite(ts) and math.isfinite(az_deg)) or not -STALE_S <= now - ts <= STALE_S:
                return None
            az = compass_to_math(az_deg)
            if s.kind == "radar":
                rng, el_deg = float(e["range_m"]), float(e["elevation_deg"])
                if not (math.isfinite(rng) and math.isfinite(el_deg)) or not 0 < rng <= s.max_range * RANGE_SLACK or abs(el_deg) > 90:
                    return None
                z = np.array([rng, az, math.radians(el_deg)])
            else:
                z = np.array([az])
        except (KeyError, TypeError, ValueError, OverflowError):
            return None
        angle = 1 if s.kind == "radar" else 0   # позиція азимута у векторі вимірювання
        z[angle] = (z[angle] + math.pi) % (2 * math.pi) - math.pi
        return (s.name, z, ts)

    # --- скан
    def tick(self) -> list[Alert]:
        with self.lock:
            buffered, self.buffer = self.buffer, []
            self.buf_count.clear()
            heard, self.heard = self.heard, set()
            now = self.clock()
            t = now - self.t0
            down = {sid for sid, st in self._sensor_status().items() if st["state"] == LOST}
            # Вік обрізаємо до одного скану: свіжа подія старшою не буває, а більше означає затримку або збитий годинник
            # датчика, і довіряти йому далі означало б зсувати треки на всю його помилку.
            ages = [min(max(now - ts, 0.0), self.scan_dt) for _, _, ts in buffered]
            self.tracker.step(t, [(name, z) for name, z, _ in buffered], heard=heard, down=down, ages=ages)
            self._assign_idents()
            self._backfill_models_locked()
            self._update_dives(t)
            self._track_losses(t, down)
            for k, v in self.tracker.dropped.items():
                self.stats[k] += v
            self.stats["scans"] += 1
            self._retry_pending_locked()
            alerts = self._evaluate(t)
            self._record_replay(alerts)
            return alerts

    def _retry_pending_locked(self) -> None:
        """Лідер із чинною орендою, чиї тривоги не записались (сховище лежало): дописуємо, щойно воно відповідає."""
        if not self.pending or not self.active:
            return
        try:
            self._fence_locked()
            self._flush_pending()
        except (NotActiveError, FencedError):
            pass   # нас відсікли: pending допишеться при наступному підвищенні
        except StoreError:
            pass   # досі лежить; відкат і лог зробило зʼєднання

    def _record_replay(self, alerts: list[Alert]) -> None:
        """Кадр для відтворення інцидентів (під self.lock). Збій запису лише в лог: трекінг від нього не залежить."""
        if self.replay is None:
            return
        try:
            self.replay.on_scan(self.clock(), self._replay_frame, alerts if self.active else [], self._replay_setup)
        except StoreError:
            pass   # сховище недоступне: це вже в логу один раз (GuardedDb), стек на кожен скан не потрібен
        except Exception:
            log.exception("запис для відтворення інцидентів не вдався")

    def _replay_frame(self) -> list[list[Any]]:
        """[id, x, y, z, vx, vy, рівень 0..2, приналежність e/f/u, coasting, висота виміряна, пікірує] для підтверджених цілей,
        найнебезпечніші першими."""
        rows: list[list[Any]] = []
        t = self.clock() - self.t0
        for tr in self.tracker.confirmed():
            zone = self._highest_zone(tr.x[:3])
            agl, ground_known = self._agl(tr.x)
            rows.append([tr.id, round(float(tr.x[0]), 1), round(float(tr.x[1]), 1), round(agl, 1),
                         round(float(tr.x[3]), 1), round(float(tr.x[4]), 1), LEVELS[zone.level] if zone else 0,
                         SIDE_CODE.get(self._identity(tr.id)["side"], "u"), int(tr.misses > self.max_coast),
                         int(ground_known and t - tr.kinds["radar"] <= ALT_RADAR_S), int(self.dive_scans.get(tr.id, 0) >= DIVE_SCANS)])
        rows.sort(key=lambda r: (-int(r[6]), int(r[0])))
        assert self.replay is not None
        return rows[: self.replay.opts.max_tracks_per_frame]

    def _replay_setup(self) -> dict[str, Any]:
        c = self.config()
        keep = ("id", "label", "pos", "max_range", "heading_deg", "fov_deg")
        return {"sensors": [{k: s[k] for k in keep} for s in c["sensors"]], "zones": c["zones"], "origin": c["origin"]}

    def _assign_idents(self) -> None:
        """Привʼязує RF-ідентифікації (модель дрона) до треків за пеленгом: береться трек із найближчим пеленгом від того
        RF-датчика, але лише якщо він у межах IDENT_GATE і однозначно ближчий за решту. Під self.lock.
        Один датчик дає не більше одного голосу на трек за скан; якщо за скан він назвав для треку різні моделі, голосу немає."""
        idents, self.ident_buffer = self.ident_buffer, []
        tracks = self.tracker.tracks
        scan: dict[tuple[int, str], set[str]] = {}
        for sid, az, model in idents:
            pos = self.sensors[sid].pos
            diffs = sorted(
                (abs((math.atan2(tr.x[1] - pos[1], tr.x[0] - pos[0]) - az + math.pi) % (2 * math.pi) - math.pi), tr.id)
                for tr in tracks)
            if not diffs or diffs[0][0] > IDENT_GATE:
                continue
            if len(diffs) > 1 and diffs[1][0] - diffs[0][0] < IDENT_AMBIGUITY:
                continue
            scan.setdefault((diffs[0][1], sid), set()).add(model)
        for (tid, sid), models in scan.items():
            if len(models) == 1:
                self.idents.setdefault(tid, {}).setdefault(sid, Counter())[next(iter(models))] += 1

    def _backfill_models_locked(self) -> None:
        """Тривога піднімається, щойно ціль зайшла в зону, а RF-датчик може назвати модель пізніше. Без цього тривога лишалась би
        без моделі назавжди: на екрані мітку брали б з живого треку (зникає разом із ним), а журнал, аудит і AI-асистент
        не мали б її взагалі. Дописуємо лише порожнє: назване раніше (і рішення оператора) не міняємо. Під self.lock.
        Тривога без запису (pending) отримує модель лише в памʼяті й піде в журнал уже з нею. Якщо запис у журнал зараз
        неможливий (не лідер, інший epoch, сховище лежить), тривога лишається без моделі, спроба повториться в наступному скані."""
        todo = {id(a): a for a in (*self.alerts, *self.pending) if a["model"] is None and a["track_id"] in self.idents}
        found = [(a, ident) for a in todo.values() if (ident := self._identity(a["track_id"]))["model"] is not None]
        if not found:
            return
        stored = [(a, i) for a, i in found if a["id"] > 0]
        if stored:
            try:
                self._fence_locked()
                for a, i in stored:
                    self.db.execute("UPDATE incidents SET model=?, model_name=?, side=? WHERE id=? AND model IS NULL",
                                    (i["model"], i["model_name"], i["side"], a["id"]))
                self.db.commit()
            except (NotActiveError, FencedError, StoreError):
                with contextlib.suppress(sqlite3.Error, StoreError):
                    self.db.rollback()
                found = [(a, i) for a, i in found if a["id"] == 0]
            finally:
                self._end_txn()
        for a, i in found:
            a["model"], a["model_name"], a["side"] = i["model"], i["model_name"], i["side"]

    @staticmethod
    def _is_diving(vx: float, vy: float, vz: float, z: float) -> bool:
        return z > 0 and vz <= -DIVE_VZ and math.atan2(-vz, math.hypot(vx, vy)) >= DIVE_ANGLE

    def _update_dives(self, t: float) -> None:
        """Рахує, скільки сканів поспіль кожна ціль пікірує (стрімко й круто знижується). Під self.lock."""
        alive = set()
        for tr in self.tracker.tracks:
            alive.add(tr.id)
            hist = self.z_hist.setdefault(tr.id, deque())
            turns = self.v_hist.setdefault(tr.id, deque())
            turns.append((t, float(tr.x[3]), float(tr.x[4])))
            while turns and t - turns[0][0] > TURN_WINDOW_S + 1e-6:
                turns.popleft()
            hist.append((t, float(tr.x[2])))
            while hist and t - hist[0][0] > DIVE_WINDOW_S + 1.0:
                hist.popleft()
            old = next((z for ts, z in hist if t - ts <= DIVE_WINDOW_S), None)   # найдавніша висота у вікні
            dropped = old is not None and t - hist[0][0] >= DIVE_WINDOW_S - 1.0 and old - float(tr.x[2]) >= DIVE_DROP_M
            mature = tr.confirmed_at is not None and t - tr.confirmed_at >= DIVE_MIN_AGE_S
            if t - tr.kinds["radar"] > DIVE_RADAR_S:   # висоту надійно міряє лише радар; з пеленгів вона блукає, і це не пікірування
                mature = False
            agl, ground_known = self._agl(tr.x)
            if not ground_known:
                agl = math.inf   # землі під ціллю не знаємо: попередження про пікірування через це не гасимо
            # зниження (dropped, vz) рахується в спільній системі: рівний політ над пагорбом це не пікірування
            if mature and dropped and self._is_diving(float(tr.x[3]), float(tr.x[4]), float(tr.x[5]), agl):
                self.dive_scans[tr.id] = self.dive_scans.get(tr.id, 0) + 1
            else:
                self.dive_scans.pop(tr.id, None)
        for tid in set(self.dive_scans) - alive:
            del self.dive_scans[tid]
        for tid in set(self.z_hist) - alive:
            del self.z_hist[tid]
        for tid in set(self.v_hist) - alive:
            del self.v_hist[tid]

    def _snapshot(self, tr: Track, t: float) -> dict[str, Any]:
        ident = self._identity(tr.id)
        zone = self._highest_zone(tr.x[:3])
        agl, ground_known = self._agl(tr.x)
        return {"id": tr.id, "t": t, "x": float(tr.x[0]), "y": float(tr.x[1]), "z": agl, "ttg": self._time_to_ground(tr.x),
                "vx": float(tr.x[3]), "vy": float(tr.x[4]), "vz": float(tr.x[5]),
                "err": math.sqrt(max(float(tr.P[0, 0] + tr.P[1, 1]), 0.0)), "diving": self.dive_scans.get(tr.id, 0) >= DIVE_SCANS,
                "alt_known": ground_known and t - tr.kinds["radar"] <= ALT_RADAR_S, "misses": tr.misses, "radar_miss": tr.radar_miss,
                "radar_miss_limit": RADAR_MISS_LIMIT, "max_misses": MAX_MISSES, "age": t - (tr.confirmed_at or t),
                "model_name": ident["model_name"], "side": ident["side"], "level": zone.level if zone else "NONE"}

    def _near_sensor_edge(self, snap: dict[str, Any]) -> bool:
        """Ціль була на краю дальності кожного датчика (понад EDGE_FRACTION дальності): зникнення схоже на виліт із зони."""
        fr = [float(np.hypot(snap["x"] - s.pos[0], snap["y"] - s.pos[1])) / s.max_range for s in self.sensors.values()]
        return bool(fr) and min(fr) > EDGE_FRACTION

    def _track_losses(self, t: float, down: set[str]) -> None:
        """Помічає підтверджені цілі, що щойно зникли з трекера, і зберігає, де їх бачили востаннє (під self.lock).
        Злиття дубліката (поруч є інша ціль) і дуже молоді треки (менше min_age_s: це шум) не рахуємо."""
        conf = {tr.id: tr for tr in self.tracker.confirmed()}
        for tid in [i for i in self.snaps if i not in conf]:
            snap = self.snaps.pop(tid)
            if snap["age"] < self.min_age_s:
                continue
            if any(math.hypot(tr.x[0] - snap["x"], tr.x[1] - snap["y"]) < MERGE_DIST for tr in conf.values()):
                continue   # злито з сусіднім треком, а не втрачено
            self.lost[tid] = {**snap, "reason": loss_reason(snap, sensors_down=bool(down), edge=self._near_sensor_edge(snap))}
        for tid in [i for i, r in self.lost.items() if t - r["t"] > LOST_KEEP_S]:
            del self.lost[tid]
        while len(self.lost) > 20:
            del self.lost[min(self.lost, key=lambda i: self.lost[i]["t"])]
        for tid, tr in conf.items():
            old = self.snaps.get(tid)
            if old is None or tr.misses == 0:
                self.snaps[tid] = self._snapshot(tr, t)   # свіжий вимір: оновлюємо «де бачили востаннє»
            else:   # екстраполяція без вимірів: лишаємо останню виміряну позицію, оновлюємо лише лічильники мовчання
                old["misses"], old["radar_miss"] = tr.misses, tr.radar_miss

    def _lost_state(self, t: float) -> list[dict[str, Any]]:
        out = []
        for r in sorted(self.lost.values(), key=lambda r: -r["t"]):
            age = t - r["t"]
            entry = {"id": r["id"], "age": round(age, 1), "reason": r["reason"], "x": round(r["x"], 1), "y": round(r["y"], 1),
                     "z": round(r["z"], 1), "vx": round(r["vx"], 1), "vy": round(r["vy"], 1), "model_name": r["model_name"],
                     "side": r["side"], "level": r["level"], "err": round(r["err"], 1)}
            ttg = r["ttg"]
            if r["reason"] == "dive" and ttg is not None:   # пікірувала: шукаємо там, де вона мала впасти
                entry["search"] = {"fx": round(r["x"] + r["vx"] * ttg, 1), "fy": round(r["y"] + r["vy"] * ttg, 1),
                                   "r": round(max(r["err"], 15.0), 1)}
            else:
                entry["search"] = search_area(r, age)
            out.append(entry)
        return out

    def _identity(self, track_id: int) -> dict[str, Any]:
        """Що відомо про тип цілі: модель, чия вона й звідки це відомо. Без RF-ідентифікації model = None.
        Якщо різні RF-датчики називають різні моделі, це суперечність: «свій/ворог» не вгадуємо, а позначаємо її явно."""
        none = {"model": None, "model_name": None, "side": "unknown", "country": None, "drone_kind": None, "shape": None,
                "identified_by": None, "identity_conflict": False}
        per_sensor = {sid: c.most_common(1)[0][0] for sid, c in self.idents.get(track_id, {}).items() if c}
        models = set(per_sensor.values())
        if not models:
            return none
        if len(models) > 1:
            return {**none, "identity_conflict": True}
        model = next(iter(models))
        info = describe(model)
        assert info is not None
        return {"model": model, "model_name": info["name"], "side": info["side"], "country": info["country"],
                "drone_kind": info["kind"], "shape": info["shape"], "identified_by": "rf", "identity_conflict": False}

    def zone_name_at(self, x: float, y: float) -> str | None:
        """Назва зони найвищого рівня в точці (для AI-асистента)."""
        zone = self._highest_zone(np.array([x, y]))
        return None if zone is None else zone.name

    def _highest_zone(self, pos: Floats) -> Zone | None:
        """Зона найвищого рівня, що містить точку (за рівних перемагає перша в списку); None, якщо точка поза зонами."""
        best: Zone | None = None
        for z in self.zones:
            if z.contains(pos) and (best is None or LEVELS[z.level] > LEVELS[best.level]):
                best = z
        return best

    def _evaluate(self, t: float) -> list[Alert]:
        new_alerts: list[Alert] = []
        for tr in self.tracker.confirmed():
            if tr.confirmed_at is None or tr.misses > self.max_coast or t - tr.confirmed_at < self.min_age_s:
                continue
            if self.require_radar and self.tracker.in_radar_cover(tr) and t - tr.kinds["radar"] > 3.0:
                continue  # у зоні радара тривогу без радарного підтвердження не піднімаємо
            zone = self._highest_zone(tr.x[:3])
            if zone is not None and LEVELS[zone.level] > LEVELS[self.max_level.get(tr.id, "NONE")]:
                self.max_level[tr.id] = zone.level
                ident = self._identity(tr.id)
                new_alerts.append({"ts": self.clock(), "track_id": tr.id, "level": zone.level, "zone": zone.name,
                                   "pos": [round(float(v), 1) for v in (tr.x[0], tr.x[1], self._agl(tr.x)[0])],
                                   "speed": round(float(np.linalg.norm(tr.x[3:5])), 1),
                                   "sensors": sorted(k for k, ts in tr.kinds.items() if t - ts < 3.0),
                                   "model": ident["model"], "model_name": ident["model_name"], "side": ident["side"],
                                   "id": 0, "status": "new", "reviewed_by": None, "reviewed_at": None, "review_note": None})
        if new_alerts:
            try:
                self._fence_locked()   # без HA це no-op; з HA: чинна ли ще наша оренда (інакше тривога йде в pending)
            except (NotActiveError, FencedError, StoreError):   # StoreError: сховище недоступне, тривога лишається в памʼяті й pending
                self._stash_pending(new_alerts)
            else:
                try:
                    for a in new_alerts:
                        a["id"] = self._insert_incident(a)
                    self.db.commit()
                except StoreError:   # відкат уже зробило зʼєднання; commit міг дійти без відповіді: дедуплікація при дописуванні
                    for a in new_alerts:
                        a["id"] = 0
                    self._stash_pending(new_alerts)
            self.alerts = (new_alerts[::-1] + self.alerts)[:200]
        alive = {tr.id for tr in self.tracker.tracks}
        for tid in list(self.max_level):
            if tid not in alive:
                del self.max_level[tid]
        for tid in list(self.idents):
            if tid not in alive:
                del self.idents[tid]
        return new_alerts

    # --- рішення оператора
    def review_incident(self, incident_id: int, status: str, by: str, note: str | None = None, *,
                        audit: AuditEntry | None = None) -> dict[str, Any] | None:
        """Записує рішення оператора (і в історію, і в сам рядок журналу). None, якщо такого інциденту нема.
        Нічого не пригнічує: max_level, трекер і зони не чіпаються. Якщо передано `audit`, рядок журналу дій іде в тій самій
        транзакції: збій відкочує все, памʼять не змінюється, піднімається AuditError (рішення без сліду не буває)."""
        if status not in VALID_REVIEW_STATUSES:
            raise ValueError(f"недопустимий статус: {status}")
        clean = (note or "").strip()[:MAX_REVIEW_NOTE] or None
        with self.lock:
            self._fence_locked()
            try:   # finally знімає FOR SHARE на ha_epoch на КОЖНОМУ виході: інакше перехоплення оренди зависло б
                if self.db.execute("SELECT 1 FROM incidents WHERE id=?", (incident_id,)).fetchone() is None:
                    return None
                ts = self.clock()
                try:
                    self.db.execute("INSERT INTO incident_reviews (incident_id, status, by, ts, note) VALUES (?,?,?,?,?)",
                                    (incident_id, status, by, ts, clean))
                    self.db.execute("UPDATE incidents SET status=?, reviewed_by=?, reviewed_at=?, review_note=? WHERE id=?",
                                    (status, by, ts, clean, incident_id))
                    if audit is not None:
                        self.audit.append_locked(audit)
                    self.db.commit()
                except Exception as e:   # не лише sqlite: збій запису журналу не має лишити напівтранзакцію на спільному зʼєднанні
                    if audit is None:
                        raise
                    with contextlib.suppress(sqlite3.Error, StoreError):
                        self.db.rollback()
                    raise AuditError(f"рішення не записано, журнал дій недоступний: {e}") from e
                for a in self.alerts:
                    if a["id"] == incident_id:
                        a["status"], a["reviewed_by"], a["reviewed_at"], a["review_note"] = status, by, ts, clean
                cur = self.db.execute("SELECT * FROM incidents WHERE id=?", (incident_id,))
                cols = [c[0] for c in cur.description]
                return dict(zip(cols, cur.fetchone(), strict=True))
            finally:
                self._end_txn()

    @property
    def db_healthy(self) -> bool:
        """False, коли сховище (PostgreSQL) зараз недоступне; SQLite і пам'ять завжди True."""
        return bool(getattr(self.db, "healthy", True))

    def _end_txn(self) -> None:
        """PostgreSQL: закриває транзакцію, що лишилась відкритою (читання після commit, вихід без запису): знімає FOR SHARE і знімок.
        SQLite: нічого (його поведінка не змінюється)."""
        if self.db.dialect == "postgres":
            with contextlib.suppress(StoreError):
                self.db.rollback()

    def incident_stats(self, since_ts: float | None = None) -> list[dict[str, Any]]:
        """Кількість інцидентів за зоною й статусом (NULL = new); since_ts відсікає старіші."""
        with self.lock:
            rows = self.db.execute("SELECT zone, COALESCE(status,'new'), count(*) FROM incidents WHERE ts >= ? "
                                   "GROUP BY zone, COALESCE(status,'new') ORDER BY zone, 2",
                                   (since_ts if since_ts is not None else float("-inf"),)).fetchall()
            self._end_txn()
        return [{"zone": z, "status": st, "count": n} for z, st, n in rows]

    # --- вихід
    def sensor_status(self) -> dict[str, SensorStatus]:
        with self.lock:
            return self._sensor_status()

    def _sensor_status(self) -> dict[str, SensorStatus]:
        """Стан кожного датчика (під self.lock): OK (озивався щойно), WAITING (ще не озивався, але час очікування не вийшов),
        LOST (мовчить довше за sensor_timeout_s). Відмову видно за мовчанням, а не за самими детекціями."""
        now = self.clock()
        out: dict[str, SensorStatus] = {}
        for sid, s in self.sensors.items():
            seen = self.last_seen.get(sid)
            age = now - (seen if seen is not None else self.since.get(sid, self.started))
            out[sid] = {"id": sid, "label": s.label, "state": self._health(seen, age), "age_s": round(age, 1) if seen is not None else None}
        return out

    def _health(self, seen: float | None, age: float) -> SensorState:
        if age > self.sensor_timeout_s:
            return "LOST"
        return "OK" if seen is not None else "WAITING"

    def degraded(self) -> list[str]:
        return [sid for sid, st in self.sensor_status().items() if st["state"] == LOST]

    def state(self, truth: Mapping[str, Floats] | None = None) -> dict[str, Any]:
        # треки змінюються в tick() з іншого потоку: без замка /api/state міг би прочитати напіноновлений стан
        with self.lock:
            return self._state(truth)

    def _state(self, truth: Mapping[str, Floats] | None) -> dict[str, Any]:
        t = self.clock() - self.t0
        tracks = []
        for tr in self.tracker.confirmed():
            ident = self._identity(tr.id)
            # висоту міряє лише радар; трек із самих пеленгів має припущені tracker.ASSUMED_ALT, а не виміряні метри
            agl, ground_known = self._agl(tr.x)
            alt_known = ground_known and t - tr.kinds["radar"] <= ALT_RADAR_S
            ttg = self._time_to_ground(tr.x) if alt_known else None
            zone = self._highest_zone(tr.x[:3])   # рівень не залежить від side: мітка «свій» приходить з неавтентифікованого RF
            diving = self.dive_scans.get(tr.id, 0) >= DIVE_SCANS
            tracks.append({
                "id": tr.id, "x": round(float(tr.x[0]), 1), "y": round(float(tr.x[1]), 1), "z": round(agl, 1),
                "vx": round(float(tr.x[3]), 1), "vy": round(float(tr.x[4]), 1),
                "speed": round(float(np.linalg.norm(tr.x[3:5])), 1),
                "err": round(float(math.sqrt(max(tr.P[0, 0] + tr.P[1, 1], 0))), 1),
                "score": round(float(tr.score(t)), 2),
                "kinds": sorted(k for k, ts in tr.kinds.items() if t - ts < 3.0),
                "coasting": tr.misses > self.max_coast, "level": zone.level if zone else "NONE",
                "vz": round(float(tr.x[5]), 1),
                "diving": diving,
                "impact": self._impact(tr.x, tr.P, ttg, self.v_hist.get(tr.id, ())) if diving and ttg is not None else None,
                # скільки секунд до землі за поточної швидкості зниження (лише коли ціль знижується)
                "ttg": None if ttg is None else round(ttg, 1),
                "alt_known": alt_known,
                "forecast": forecast(tr.x, tr.P),
                **ident,
            })
        out: dict[str, Any] = {
            "t": round(t, 1), "tracks": tracks, "stats": dict(self.stats), "calibration": self.calibration,
            "sensors": list(self._sensor_status().values()), "layout_rev": self.layout_rev,
            "tentative": sum(1 for tr in self.tracker.tracks if tr.state == "TENTATIVE"), "lost": self._lost_state(t),
            "terrain_error": self.terrain_error}
        if truth is not None:
            out["truth"] = {k: [round(float(v), 1) for v in p[:3]] for k, p in truth.items()}
        return out

    @staticmethod
    def _sigma_display(s: Sensor) -> list[float]:
        """Похибка датчика для людини: радар (дальність м, азимут °, кут місця °), пеленговий (азимут °)."""
        if s.kind == "radar":
            return [round(float(s.sigma[0]), 2), round(math.degrees(float(s.sigma[1])), 2), round(math.degrees(float(s.sigma[2])), 2)]
        return [round(math.degrees(float(s.sigma[0])), 2)]

    def config(self) -> dict[str, Any]:
        return {
            "sensors": [{"id": s.name, "kind": s.kind, "label": s.label, "type": s.type_id, "pos": s.pos[:2].tolist(),
                         "height": round(float(s.pos[2]), 1) if len(s.pos) > 2 else 0.0,
                         "max_range": s.max_range, "heading_deg": round(math_to_compass(s.heading), 1),
                         "fov_deg": round(math.degrees(s.fov), 1), "vfov_deg": round(math.degrees(s.vfov), 1),
                         "tilt_deg": round(math.degrees(s.tilt), 1), "pd": s.pd, "sigma": self._sigma_display(s)}
                        for s in list(self.sensors.values())],
            "layout_rev": self.layout_rev,
            "zones": [z.as_dict() for z in self.zones],
            "origin": {"lat": self.origin[0], "lon": self.origin[1]},
            "scan_dt": self.scan_dt,
            "terrain": self.ground is not None,   # чи враховує трекер рельєф у висотах
        }
