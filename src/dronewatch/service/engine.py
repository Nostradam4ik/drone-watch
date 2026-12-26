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
from collections.abc import Callable, Iterable, Mapping
from typing import Any, Literal, TypedDict

import numpy as np

from dronewatch.fusion.models import Floats, Sensor
from dronewatch.fusion.tracker import Tracker
from dronewatch.service.audit import AuditEntry, AuditLog
from dronewatch.service.auth import SensorAuth
from dronewatch.service.forecast import forecast
from dronewatch.service.intake import IngestResult, Intake, screen
from dronewatch.service.journal import Alert, Journal, open_leader_db
from dronewatch.service.replay import SIDE_CODE, ReplayOptions, ReplayRecorder
from dronewatch.service.store import STORE_ERRORS, Db, Store, StoreError
from dronewatch.service.terrain import GroundFrame, Terrain, agl, time_to_ground
from dronewatch.service.watch import ALT_RADAR_S, TrackWatch, impact
from dronewatch.service.writer import JournalWriter, ScanWork
from dronewatch.service.zones import LEVELS, Level, Zone, highest_zone

log = logging.getLogger("dronewatch.engine")
SensorState = Literal["OK", "WAITING", "LOST"]
DEFAULT_ORIGIN = (48.8584, 2.2945)   # Ейфелева вежа: куди на карті світу ставимо (0, 0) системи координат
OK, WAITING, LOST = "OK", "WAITING", "LOST"   # стан здоровʼя датчика
WRITE_WAIT_S = 0.2   # скільки скан чекає на запис у сховище, перш ніж іти далі (репліка може мовчати десятки секунд)
REARM_MARGIN_M = 50.0   # трек, що вийшов за критичну зону далі за стільки метрів, дзвонить знову (підібрано в симуляції)


class SensorStatus(TypedDict):
    id: str
    label: str
    state: SensorState
    age_s: float | None


def math_to_compass(rad: float) -> float:
    return (90.0 - math.degrees(rad)) % 360.0


class Engine:
    def __init__(self, sensors: Iterable[Sensor], zones: list[Zone], db_path: str = ":memory:", scan_dt: float = 0.5,
                 min_age_s: float = 5.0, require_radar: bool = True, max_coast: int = 2, sensor_timeout_s: float = 5.0,
                 clock: Callable[[], float] = time.time, max_events_per_sensor: int = 150, max_tracks: int = 200,
                 auth: SensorAuth | None = None, origin: tuple[float, float] = DEFAULT_ORIGIN,
                 replay: ReplayOptions | None = None, standby: bool = False,
                 terrain: Terrain | None = None, terrain_error: str | None = None,
                 write_wait_s: float | None = None) -> None:
        # write_wait_s: скільки tick чекає на запис скану; None: до кінця (тести, оцінка)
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
        self.intake = Intake()   # буфер подій до наступного скану; свого замка не має, тож лише під self.lock
        self._hint_log_after = 0.0
        self.watch = TrackWatch()   # пам'ять про цілі між сканами; свого замка не має, тож лише під self.lock
        # Один замок на весь змінюваний стан: його беруть і HTTP-потоки (ingest, state), і потік MQTT, і цикл сканів.
        self.lock = threading.Lock()
        self.max_level: dict[int, Level] = {}   # track_id -> найвищий рівень, що вже дав тривогу (CRITICAL забуває _rearm_critical)
        self.stats: dict[str, int] = dict.fromkeys(
            ("events_in", "events_rejected", "events_unauthorized", "events_dropped", "heartbeats", "scans",
             "scan_errors", "write_errors", "tracks_capped", "bearings_truncated"), 0)
        self.calibration: dict[str, Any] = {"done": False, "note": "не виконано"}
        # Сховище, роль лідер/резерв і тривоги; має свій db_lock. Годинник читаємо через self.clock: його підміняють.
        self.journal = Journal(db_path, standby=standby, replay=replay, clock=lambda: self.clock())
        # номери треків ідуть далі за відновлені тривоги: нова ціль не має зватися так само, як стара
        self.tracker.next_id = max((a["track_id"] for a in self.journal.alerts), default=0) + 1
        self.write_wait_s = write_wait_s
        # те, що скан пише в сховище, виконує окремий потік; збій запису йде в stats.write_errors, навіть коли скан його не чекав
        self._writer = JournalWriter(self._persist, on_error=lambda _e: self.count("write_errors"))

    # --- те, що живе в журналі, але читається (а db і alerts у тестах і підміняються) через Engine
    @property
    def db(self) -> Db:
        return self.journal.db

    @db.setter
    def db(self, value: Db) -> None:
        self.journal.db = value

    @property
    def alerts(self) -> list[Alert]:
        return self.journal.alerts

    @alerts.setter
    def alerts(self, value: list[Alert]) -> None:
        self.journal.alerts = value

    def alert_frame(self) -> dict[str, Any]:
        return self.journal.frame()

    @property
    def pending(self) -> list[Alert]:
        return self.journal.pending

    @property
    def audit(self) -> AuditLog:
        return self.journal.audit

    @property
    def replay(self) -> ReplayRecorder | None:
        return self.journal.replay

    @property
    def active(self) -> bool:
        return self.journal.active

    @property
    def epoch(self) -> int | None:
        return self.journal.epoch

    @property
    def db_healthy(self) -> bool:
        return self.journal.healthy

    # --- HA: роль резерв/лідер
    def activate(self, target: "str | Store", epoch: int) -> None:
        """Стає лідером: відкриває справжній файл БД, захоплює запобіжник epoch у самому файлі (FencedError, якщо там уже новіший),
        дописує тривоги, підняті без оренди (failover=1). Той самий epoch удруге дозволений: лідер, що повернувся до Redis."""
        db = open_leader_db(target, epoch)   # без замка: чекати на сховище не мають ні сканування, ні прийом
        with self.journal.db_lock:
            self.journal.adopt(db, epoch)
        self._skip_known_numbers()   # до першого скану лідера, а не після нього

    def deactivate(self) -> None:
        """Більше не лідер: назад на :memory:. Тривоги далі йдуть у pending і показуються, але нічого не пишеться у файл."""
        with self.journal.db_lock:
            self.journal.deactivate()

    def fence(self) -> None:
        """Перевірка перед записом: чинна ли ще наша епоха у файлі. NotActiveError, якщо ми не лідер; FencedError (і перехід у
        резерв), якщо у файлі новіший epoch. Без HA (epoch None) нічого не робить."""
        with self.journal.db_lock:
            self.journal.check()

    # --- вхід
    def reset(self) -> None:
        """Новий сеанс трекінгу (журнал інцидентів лишається)."""
        with self.lock:
            self._reset_locked()

    def _reset_locked(self) -> None:
        # номери треків тягнемо далі: тривоги в списку й журналі не мають злитися з новою ціллю під тим самим номером
        self.tracker = self._build_tracker(list(self.sensors.values()), first_id=self.tracker.next_id)
        self.intake.clear()
        self.watch.clear()
        self.max_level.clear()
        if self.replay is not None:
            self._writer.submit(ScanWork(reset_replay=True))   # дописує потік запису, після всього, що вже в черзі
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

    def set_sensors(self, sensors: Iterable[Sensor], zones: list[Zone] | None = None) -> None:
        """Нова розстановка датчиків (демо), за потреби разом із новими зонами. Старі треки й рівні тривог втрачають сенс,
        тож це ще й новий сеанс трекінгу. Датчик, якого щойно додали, «очікується», а не «втрачений»:
        відлік його мовчання йде від моменту додавання."""
        sensors = list(sensors)
        with self.lock:
            if zones is not None:
                self.zones = zones
            now = self.clock()
            self.sensors = {s.name: s for s in sensors}   # підміна цілим словником: intake.screen читає його поза замком
            self.since = {s.name: self.since.get(s.name, now) for s in sensors}
            self.intake.retain(self.sensors)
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
        Перевірка йде поза замком (`intake.screen`), у буфер і лічильники пакет потрапляє одним захопленням замка.
        trusted=True лише для подій, які вже автентифікував лідер (релей у резерв): ключ не перевіряється, решта перевірок та сама."""
        now = self.clock()
        screened = screen(events, now, sensors=lambda: self.sensors, auth=self.auth, max_per_sensor=self.max_events_per_sensor,
                          trusted=trusted)
        with self.lock:
            accepted, dropped = self.intake.commit(screened, now, max_per_sensor=self.max_events_per_sensor, sensors=self.sensors)
            self.stats["events_in"] += accepted
            self.stats["heartbeats"] += len(screened.beats)
            self.stats["events_rejected"] += screened.invalid
            self.stats["events_dropped"] += dropped
            self.stats["events_unauthorized"] += screened.denied
        return IngestResult(accepted + len(screened.beats), screened.invalid + dropped + screened.denied, screened.denied,
                            screened.relay)

    # --- скан
    def tick(self) -> list[Alert]:
        """Один скан. Під self.lock лише памʼять; запис віддається потоку запису, чекаємо на нього вже без замка."""
        work = ScanWork()
        with self.lock:
            buffered, heard, classes = self.intake.drain()
            assignments: dict[int, int] = {}
            now = self.clock()
            t = now - self.t0
            down = {sid for sid, st in self._sensor_status().items() if st["state"] == LOST}
            # Вік обрізаємо до одного скану: свіжа подія старшою не буває, а більше означає затримку або збитий годинник
            # датчика, і довіряти йому далі означало б зсувати треки на всю його помилку.
            ages = [min(max(now - ts, 0.0), self.scan_dt) for _, _, ts in buffered]
            self.tracker.step(t, [(name, z) for name, z, _ in buffered], heard=heard, down=down, ages=ages,
                              assignments=assignments if classes else None)
            work.rf_changes = self.watch.assign_idents(self.intake.take_idents(), self.tracker.tracks, self.sensors, t)
            work.idents = {tid: self.watch.identity(tid) for tid in self.watch.idents}   # знімок для backfill_models
            self.watch.update_dives(t, self.tracker.tracks, self.ground)
            self.watch.track_losses(t, self.tracker.confirmed(), down=down, sensors=self.sensors, ground=self.ground,
                                    zones=self.zones, min_age_s=self.min_age_s)
            for k, v in self.tracker.dropped.items():
                self.stats[k] += v
            self.stats["scans"] += 1
            alerts = work.alerts = self._evaluate(t)
            if self.replay is not None:
                try:
                    work.replay = (self.clock(), self._replay_frame(), self._replay_setup() if alerts else None)
                except Exception:
                    log.exception("запис для відтворення інцидентів не вдався")
            idle = self._writer.submit(work)
            if classes or self.watch.radar.votes:
                try:
                    self.watch.radar.update(t, {tr.id for tr in self.tracker.tracks}, buffered, classes,
                                            assignments, self.sensors, self.scan_dt)
                except Exception:
                    self._drop_radar_hints()
        # З обмеженим очікуванням: поки потік зайнятий попередніми сканами, не чекаємо зовсім, інакше кожен скан платив би за
        # зависле сховище. Без обмеження чекаємо завжди.
        if (idle or self.write_wait_s is None) and work.done.wait(self.write_wait_s) and work.error is not None:
            raise work.error
        return alerts

    def _drop_radar_hints(self) -> None:
        # Збій підказки не повинен зривати розсилку тривог чи спричиняти скидання трекера.
        self.watch.radar.votes.clear()
        now = time.monotonic()
        if now >= self._hint_log_after:
            self._hint_log_after = now + 60
            log.exception("Radar hints unavailable")

    def flush_writes(self, timeout: float) -> bool:
        """True, якщо все, що скани віддали на запис, виконано в межах timeout."""
        return self._writer.flush(timeout)

    def close(self) -> None:
        """Зупинка сервісу: дописати чергу (не довше кількох секунд, якщо сховище зависло)."""
        self._writer.close()

    def _persist(self, work: ScanWork) -> None:
        """У потоці запису. Порядок той самий, що був у скані: моделі, дописування pending, нові тривоги, відтворення."""
        failures = self.journal.write_failures
        with self.journal.db_lock:
            if work.reset_replay and self.replay is not None:
                try:
                    self.replay.flush()
                except Exception:
                    log.exception("не вдалося дописати запис відтворення перед скиданням")
            self.journal.backfill_models(work.idents, work.idents.__getitem__)
            self.journal.retry_pending()
            if work.alerts:
                self.journal.record(work.alerts)
            self._record_replay(work)
            if work.rf_changes and self.active:
                self.journal.record_rf_changes(work.rf_changes)
            failed = self.journal.write_failures - failures
        self._skip_known_numbers()
        if failed:   # уже без db_lock: лічильник бере замок рушія
            self.count("write_errors", failed)

    def _skip_known_numbers(self) -> None:
        """Журнал міг прочитатись не при старті, а пізніше, або прийти від іншого лідера: нова ціль не має взяти номера старої."""
        top = max((a["track_id"] for a in self.journal.alerts), default=0)
        if top >= self.tracker.next_id:
            with self.lock:
                self.tracker.next_id = max(self.tracker.next_id, top + 1)

    def _record_replay(self, work: ScanWork) -> None:
        """Кадр для відтворення інцидентів (у потоці запису). Збій запису лише в лог: трекінг від нього не залежить."""
        if self.replay is None or work.replay is None:
            return
        ts, frame, setup = work.replay
        try:
            self.replay.on_scan(ts, lambda: frame, work.alerts if self.active else [], lambda: setup or {})
        except StoreError:
            pass   # сховище недоступне: це вже в логу один раз (GuardedDb), стек на кожен скан не потрібен
        except Exception as e:
            with contextlib.suppress(*STORE_ERRORS):   # спільне зʼєднання: невдалий запис не має лишити відкриту транзакцію
                self.db.rollback()
            if not isinstance(e, sqlite3.Error) or self.db_healthy:   # про збій журналу вже є рядок у лозі
                log.exception("запис для відтворення інцидентів не вдався")

    def _replay_frame(self) -> list[list[Any]]:
        """[id, x, y, z, vx, vy, рівень 0..2, приналежність e/f/u, coasting, висота виміряна, пікірує] для підтверджених цілей,
        найнебезпечніші першими."""
        rows: list[list[Any]] = []
        t = self.clock() - self.t0
        for tr in self.tracker.confirmed():
            zone = highest_zone(self.zones, tr.x[:3])
            height, ground_known = agl(self.ground, tr.x)
            rows.append([tr.id, round(float(tr.x[0]), 1), round(float(tr.x[1]), 1), round(height, 1),
                         round(float(tr.x[3]), 1), round(float(tr.x[4]), 1), LEVELS[zone.level] if zone else 0,
                         SIDE_CODE.get(self.watch.identity(tr.id)["side"], "u"), int(tr.misses > self.max_coast),
                         int(ground_known and t - tr.kinds["radar"] <= ALT_RADAR_S), int(self.watch.diving(tr.id))])
        rows.sort(key=lambda r: (-int(r[6]), int(r[0])))
        assert self.replay is not None
        return rows[: self.replay.opts.max_tracks_per_frame]

    def _replay_setup(self) -> dict[str, Any]:
        c = self.config()
        keep = ("id", "label", "pos", "max_range", "heading_deg", "fov_deg")
        return {"sensors": [{k: s[k] for k in keep} for s in c["sensors"]], "zones": c["zones"], "origin": c["origin"]}

    def zone_name_at(self, x: float, y: float) -> str | None:
        """Назва зони найвищого рівня в точці (для AI-асистента)."""
        zone = highest_zone(self.zones, np.array([x, y]))
        return None if zone is None else zone.name

    def _rearm_critical(self) -> None:
        """Трек, що вийшов з усіх критичних зон далі за REARM_MARGIN_M, після повернення дзвонить CRITICAL знову: без радара він міг
        перескочити на іншу ціль, і для неї тривоги ще не було. Рахується й трек без свіжих детекцій. WARNING не повторюється."""
        critical = [z for z in self.zones if z.level == "CRITICAL"]
        for tr in self.tracker.confirmed():
            if self.max_level.get(tr.id) == "CRITICAL" and all(z.beyond(tr.x[:3], REARM_MARGIN_M) for z in critical):
                self.max_level[tr.id] = "WARNING"

    def _evaluate(self, t: float) -> list[Alert]:
        self._rearm_critical()
        new_alerts: list[Alert] = []
        for tr in self.tracker.confirmed():
            if tr.confirmed_at is None or tr.misses > self.max_coast or t - tr.confirmed_at < self.min_age_s:
                continue
            if self.require_radar and self.tracker.in_radar_cover(tr) and t - tr.kinds["radar"] > 3.0:
                continue  # у зоні радара тривогу без радарного підтвердження не піднімаємо
            zone = highest_zone(self.zones, tr.x[:3])
            if zone is not None and LEVELS[zone.level] > LEVELS[self.max_level.get(tr.id, "NONE")]:
                self.max_level[tr.id] = zone.level
                ident = self.watch.identity(tr.id)
                new_alerts.append({"ts": self.clock(), "track_id": tr.id, "level": zone.level, "zone": zone.name,
                                   "pos": [round(float(v), 1) for v in (tr.x[0], tr.x[1], agl(self.ground, tr.x)[0])],
                                   "speed": round(float(np.linalg.norm(tr.x[3:5])), 1),
                                   "sensors": sorted(k for k, ts in tr.kinds.items() if t - ts < 3.0),
                                   "model": ident["model"], "model_name": ident["model_name"], "side": ident["side"],
                                   "id": 0, "status": "new", "reviewed_by": None, "reviewed_at": None, "review_note": None})
        if new_alerts:
            self.journal.show(new_alerts)
        alive = {tr.id for tr in self.tracker.tracks}
        for tid in list(self.max_level):
            if tid not in alive:
                del self.max_level[tid]
        self.watch.forget_idents(alive)
        return new_alerts

    # --- рішення оператора
    def review_incident(self, incident_id: int, status: str, by: str, note: str | None = None, *,
                        audit: AuditEntry | None = None) -> dict[str, Any] | None:
        """Записує рішення оператора (і в історію, і в сам рядок журналу). None, якщо такого інциденту нема.
        Нічого не пригнічує: max_level, трекер і зони не чіпаються. Якщо передано `audit`, рядок журналу дій іде в тій самій
        транзакції: збій відкочує все, памʼять не змінюється, піднімається AuditError (рішення без сліду не буває)."""
        with self.journal.db_lock:
            return self.journal.review(incident_id, status, by, note, audit)

    def incident_stats(self, since_ts: float | None = None) -> list[dict[str, Any]]:
        """Кількість інцидентів за зоною й статусом (NULL = new); since_ts відсікає старіші."""
        with self.journal.db_lock:
            return self.journal.stats(since_ts)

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
            seen = self.intake.last_seen.get(sid)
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
        tracks: list[dict[str, Any]] = []
        for tr in self.tracker.confirmed():
            ident = self.watch.identity(tr.id)
            # висоту міряє лише радар; трек із самих пеленгів має припущені tracker.ASSUMED_ALT, а не виміряні метри
            height, ground_known = agl(self.ground, tr.x)
            alt_known = ground_known and t - tr.kinds["radar"] <= ALT_RADAR_S
            ttg = time_to_ground(self.ground, tr.x) if alt_known else None
            zone = highest_zone(self.zones, tr.x[:3])   # рівень не залежить від side: мітка «свій» приходить з неавтентифікованого RF
            diving = self.watch.diving(tr.id)
            tracks.append({
                "id": tr.id, "x": round(float(tr.x[0]), 1), "y": round(float(tr.x[1]), 1), "z": round(height, 1),
                "vx": round(float(tr.x[3]), 1), "vy": round(float(tr.x[4]), 1),
                "speed": round(float(np.linalg.norm(tr.x[3:5])), 1),
                "err": round(float(math.sqrt(max(tr.P[0, 0] + tr.P[1, 1], 0))), 1),
                "score": round(float(tr.score(t)), 2),
                "kinds": sorted(k for k, ts in tr.kinds.items() if t - ts < 3.0),
                "coasting": tr.misses > self.max_coast, "level": zone.level if zone else "NONE",
                "vz": round(float(tr.x[5]), 1),
                "diving": diving,
                "impact": impact(tr.x, tr.P, ttg, self.zones, self.watch.v_hist.get(tr.id, ())) if diving and ttg is not None else None,
                # скільки секунд до землі за поточної швидкості зниження (лише коли ціль знижується)
                "ttg": None if ttg is None else round(ttg, 1),
                "alt_known": alt_known,
                "forecast": forecast(tr.x, tr.P),
                **ident,
                **(self.watch.rf[tr.id].snapshot(t) if tr.id in self.watch.rf else {}),
            })
        if self.watch.radar.votes:
            try:
                for track in tracks:
                    rf = track["model"] is not None or track["identity_conflict"]
                    track.update(self.watch.radar.snapshot(track["id"], t, rf))
            except Exception:
                self._drop_radar_hints()
                for track in tracks:
                    track.pop("radar_hint", None)
        out: dict[str, Any] = {
            "t": round(t, 1), "tracks": tracks, "stats": dict(self.stats), "calibration": self.calibration,
            "sensors": list(self._sensor_status().values()), "layout_rev": self.layout_rev,
            "tentative": sum(1 for tr in self.tracker.tracks if tr.state == "TENTATIVE"), "lost": self.watch.lost_state(t),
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
