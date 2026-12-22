"""Прийом подій датчиків: автентифікація й перевірка, буфер до наступного скану. Вхід недовірений (HTTP, MQTT).
Замка тут немає: `screen` спільного стану не міняє й іде поза замком, а методи Intake кличе лише Engine під своїм self.lock.
Ключі, стелі й розстановку Intake не запамʼятовує: Engine передає чинні щоразу, тож зміна після старту діє одразу."""
import math
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from dronewatch.fusion.models import Floats, Sensor
from dronewatch.service.auth import SensorAuth
from dronewatch.service.catalog import DRONES, UNKNOWN_MODEL
from dronewatch.service.radar_class import target_class

STALE_S = 2.0          # події старші за це відкидаються; події з майбутнього (розбіжність годинників) теж, понад цей допуск
RANGE_SLACK = 1.5      # радар може трохи перебрати max_range (шум, повільне згасання), але не вдвічі
MAX_MODEL_LEN = 40
MAX_IDENTS_PER_SCAN = 500
Measurement = tuple[str, Floats, float]        # (датчик, вимірювання у внутрішньому форматі трекера, його ts)


@dataclass(frozen=True, slots=True)
class IngestResult:
    """accepted: прийняті детекції й heartbeat; rejected: усе відхилене (невалідне, понад стелю, без ключа);
    unauthorized: частина rejected."""
    accepted: int
    rejected: int
    unauthorized: int
    relay: list[dict[str, Any]] = field(default_factory=list)   # події, що пройшли автентифікацію, БЕЗ ключа (для релея в резерв)


@dataclass(slots=True)
class Screened:
    """Підсумок перевірки пакета подій (без замка): що можна класти в буфер і що відхилено та чому."""
    beats: list[str] = field(default_factory=list)
    parsed: list[Measurement] = field(default_factory=list)
    classes: dict[int, str] = field(default_factory=dict)
    idents: dict[int, str] = field(default_factory=dict)   # індекс у parsed -> ключ моделі (гине разом зі своїм вимірюванням)
    invalid: int = 0
    dropped: int = 0
    denied: int = 0
    relay: list[dict[str, Any]] = field(default_factory=list)


def compass_to_math(deg: float) -> float:
    return math.radians(90.0 - deg)


def to_internal(s: Sensor, e: Mapping[str, Any], now: float) -> Measurement | None:
    """Подія датчика s -> (датчик, вимірювання) або None. Вхід недовірений: NaN/Infinity у JSON, нефізичні значення
    й мітки часу з майбутнього відхиляються тут, а не доходять до фільтра (один NaN робив трек з NaN у стані)."""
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


def screen(events: Iterable[Mapping[str, Any]], now: float, *, sensors: Callable[[], Mapping[str, Sensor]],
           auth: SensorAuth | None, max_per_sensor: int, trusted: bool) -> Screened:
    """Перевіряє пакет без замка. auth=None означає, що автентифікацію вимкнено конфігом; значення за замовчуванням немає
    навмисно, щоб її не можна було забути передати. sensors: функція, бо розстановку підміняють цілим словником з іншого потоку."""
    out = Screened()
    taken: Counter[str] = Counter()   # підказка без замка: не валідуємо більше за стелю від одного датчика в пакеті
    for e in events:
        sid = e.get("sensor_id")
        if not isinstance(sid, str):   # з MQTT може прийти що завгодно, зокрема нехешований список: це не повинно валити ingest
            out.invalid += 1
            continue
        if not trusted and auth is not None and not auth.verify(sid, e.get("key")):
            out.denied += 1
            continue
        out.relay.append({k: v for k, v in e.items() if k != "key"})   # пройшла автентифікацію: можна дзеркалити в резерв
        if e.get("heartbeat"):
            if sid in sensors():
                out.beats.append(sid)
            else:
                out.invalid += 1
        elif taken[sid] >= max_per_sensor:
            out.dropped += 1
        elif (s := sensors().get(sid)) is None or (z := to_internal(s, e, now)) is None:
            out.invalid += 1
        else:
            taken[sid] += 1
            out.parsed.append(z)
            if s.label == "radar" and (value := target_class(e.get("target_class"))) is not None:
                out.classes[len(out.parsed) - 1] = value
            model = e.get("drone_model")
            # лише RF-датчик розпізнає протокол дрона; модель від радара чи мікрофона ігноруємо, а не довіряємо
            if isinstance(model, str) and 0 < len(model) <= MAX_MODEL_LEN and s.label == "rf":
                out.idents[len(out.parsed) - 1] = model if model in DRONES else UNKNOWN_MODEL
    return out


class Intake:
    def __init__(self) -> None:
        self.buffer: list[Measurement] = []
        self.buf_count: Counter[str] = Counter()   # подій у буфері від кожного датчика (для стелі)
        self.classes: dict[int, str] = {}
        self.ident_buffer: list[tuple[str, float, str]] = []
        self.heard: set[str] = set()            # датчики, що озивалися з попереднього скану
        self.last_seen: dict[str, float] = {}   # sensor_id -> час, коли від датчика востаннє щось прийшло (подія або heartbeat)

    def commit(self, screened: Screened, now: float, *, max_per_sensor: int,
               sensors: Mapping[str, Sensor]) -> tuple[int, int]:
        """Кладе перевірений пакет у буфер. Повертає (прийнято вимірювань, відкинуто стелею разом із відкинутими при перевірці).
        sensors: розстановка зараз (під замком рушія). Перевірка пакета йшла поза замком, тож датчик міг зникнути між нею й
        кладенням: його події й heartbeat відкидаються, інакше скан упав би на невідомому датчику."""
        dropped, accepted = screened.dropped, 0
        for sid in screened.beats:
            if sid in sensors:
                self._mark(sid, now)
        for i, z in enumerate(screened.parsed):
            if z[0] not in sensors or self.buf_count[z[0]] >= max_per_sensor:   # остаточна перевірка: буфер і розстановка спільні
                dropped += 1
                continue
            self.buf_count[z[0]] += 1
            if sensors[z[0]].label == "radar" and i in screened.classes:
                self.classes[len(self.buffer)] = screened.classes[i]
            self.buffer.append(z)
            model = screened.idents.get(i)
            # лише для прийнятого вимірювання, тобто під тією ж стелею датчика
            if model is not None and len(self.ident_buffer) < MAX_IDENTS_PER_SCAN:
                self.ident_buffer.append((z[0], float(z[1][0]), model))
            self._mark(z[0], now)
            accepted += 1
        return accepted, dropped

    def _mark(self, sensor_id: str, now: float) -> None:
        """Датчик озвався."""
        self.last_seen[sensor_id] = now
        self.heard.add(sensor_id)

    def drain(self) -> tuple[list[Measurement], set[str], dict[int, str]]:
        """На початку скану: (накопичені вимірювання, хто озивався, класи за індексом); далі збираємо з нуля."""
        buffered, self.buffer = self.buffer, []
        self.buf_count.clear()
        heard, self.heard = self.heard, set()
        classes, self.classes = self.classes, {}
        return buffered, heard, classes

    def take_idents(self) -> list[tuple[str, float, str]]:
        found, self.ident_buffer = self.ident_buffer, []
        return found

    def clear(self) -> None:
        """Новий сеанс трекінгу: накопичене викидаємо, а коли датчик озивався, памʼятаємо."""
        self.buffer.clear()
        self.classes.clear()
        self.buf_count.clear()
        self.ident_buffer.clear()

    def retain(self, sensors: Mapping[str, Sensor]) -> None:
        """Нова розстановка: про прибрані датчики забуваємо."""
        self.last_seen = {k: v for k, v in self.last_seen.items() if k in sensors}
        self.heard &= set(sensors)
