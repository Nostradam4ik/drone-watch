"""Пам'ять про цілі між сканами: модель за RF, пікірування й точка падіння, зниклі цілі. Рівня тривоги це не міняє й у базу
нічого не пише. Замка тут немає: методи TrackWatch кличе лише Engine під своїм self.lock."""
import math
from collections import Counter, deque
from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np

from dronewatch.fusion.models import Floats, Sensor
from dronewatch.fusion.tracker import MAX_MISSES, MERGE_DIST, RADAR_MISS_LIMIT, Track
from dronewatch.service.catalog import UNKNOWN_MODEL, describe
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
from dronewatch.service.radar_class import RadarHints
from dronewatch.service.rf_changes import RFChange, RFHistory
from dronewatch.service.terrain import GroundFrame, agl, time_to_ground
from dronewatch.service.zones import Zone, highest_zone

IDENT_GATE = math.radians(15)    # RF-ідентифікація привʼязується до треку, якщо пеленг збігається з ним у межах цього кута
IDENT_AMBIGUITY = math.radians(4)   # два треки майже на одному пеленгу: невідомо, чия це модель, тож ідентифікацію не чіпаємо
DIVE_VZ = 4.0                    # м/с: так швидко має знижуватись ціль, щоб це вважалось пікіруванням, а не шумом висоти
DIVE_ANGLE = math.radians(10)    # і кут пікірування не менший за цей (відносно горизонту)
DIVE_SCANS = 5                   # стільки сканів поспіль (шум одного скану не рахується)
DIVE_DROP_M = 20.0               # і за вікно нижче висота справді впала щонайменше на стільки метрів (оцінка швидкості сама по собі шумить)
DIVE_WINDOW_S = 4.0
IMPACT_FLOOR_M = 16.0            # м: мінімальний запас кола точки падіння, підібраний на піке симулятора (див. impact)
DIVE_RADAR_S = 1.5                # трек має мати радарне підтвердження не старіше за стільки секунд
ALT_RADAR_S = 5.0                 # висота показується як виміряна, поки останній радарний вимір не старший за це (інакше UI: «—»)
DIVE_MIN_AGE_S = 6.0             # трек молодший за це не оцінюємо: у щойно створеного треку швидкість ще не зійшлась і стрибає


def impact(x: Floats, P: Floats, ttg: float, zones: Sequence[Zone],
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
    zone = highest_zone(zones, point)
    return {"x": round(float(point[0]), 1), "y": round(float(point[1]), 1), "r": r,
            "zone": None if zone is None else zone.name,
            "near_edge": any(abs(float(np.linalg.norm(point - z.center)) - z.radius) <= r for z in zones)}


def _is_diving(vx: float, vy: float, vz: float, z: float) -> bool:
    return z > 0 and vz <= -DIVE_VZ and math.atan2(-vz, math.hypot(vx, vy)) >= DIVE_ANGLE


def _near_sensor_edge(snap: dict[str, Any], sensors: Mapping[str, Sensor]) -> bool:
    """Ціль була на краю дальності кожного датчика (понад EDGE_FRACTION дальності): зникнення схоже на виліт із зони."""
    fr = [float(np.hypot(snap["x"] - s.pos[0], snap["y"] - s.pos[1])) / s.max_range for s in sensors.values()]
    return bool(fr) and min(fr) > EDGE_FRACTION


class TrackWatch:
    def __init__(self) -> None:
        # track_id -> датчик -> голоси за модель. Один датчик дає один голос на трек за скан, а ключі моделей обмежені каталогом,
        # тож памʼять тут обмежена числом треків x датчиків x розміром каталогу
        self.rf: dict[int, RFHistory] = {}
        self.radar = RadarHints()
        self.idents: dict[int, dict[str, Counter[str]]] = {}
        self.dive_scans: dict[int, int] = {}   # track_id -> скільки сканів поспіль ціль пікірує
        self.z_hist: dict[int, deque[tuple[float, float]]] = {}   # track_id -> (час, висота) за останні секунди
        self.v_hist: dict[int, deque[tuple[float, float, float]]] = {}   # track_id -> (час, vx, vy): чи ціль повертає
        self.snaps: dict[int, dict[str, Any]] = {}   # track_id -> останній відомий стан підтвердженої цілі (для розбору зникнення)
        self.lost: dict[int, dict[str, Any]] = {}    # track_id -> запис про зниклу ціль (показуємо LOST_KEEP_S секунд)

    def clear(self) -> None:
        """Новий сеанс трекінгу."""
        self.rf.clear()
        self.radar.votes.clear()
        self.idents.clear()
        self.dive_scans.clear()
        self.z_hist.clear()
        self.v_hist.clear()
        self.snaps.clear()   # новий сеанс: старі треки зникли не самі, а скинуті, тож «втрачених» з них не буде
        self.lost.clear()

    # --- хто це
    def assign_idents(self, found: list[tuple[str, float, str]], tracks: list[Track], sensors: Mapping[str, Sensor],
                      t: float) -> list[RFChange]:
        """Привʼязує RF-ідентифікації (модель дрона) до треків за пеленгом: береться трек із найближчим пеленгом від того
        RF-датчика, але лише якщо він у межах IDENT_GATE і однозначно ближчий за решту.
        Один датчик дає не більше одного голосу на трек за скан; якщо за скан він назвав для треку різні моделі, голосу немає."""
        scan: dict[tuple[int, str], set[str]] = {}
        for sid, az, model in found:
            pos = sensors[sid].pos
            diffs = sorted(
                (abs((math.atan2(tr.x[1] - pos[1], tr.x[0] - pos[0]) - az + math.pi) % (2 * math.pi) - math.pi), tr.id)
                for tr in tracks)
            if not diffs or diffs[0][0] > IDENT_GATE:
                continue
            if len(diffs) > 1 and diffs[1][0] - diffs[0][0] < IDENT_AMBIGUITY:
                continue
            scan.setdefault((diffs[0][1], sid), set()).add(model)
        fresh: dict[int, set[str]] = {}
        for (tid, sid), models in scan.items():
            self.rf.setdefault(tid, RFHistory())
            if len(models) == 1:
                model = next(iter(models))
                self.idents.setdefault(tid, {}).setdefault(sid, Counter())[model] += 1
                fresh.setdefault(tid, set()).add(model)
            else:
                fresh.setdefault(tid, set()).add(UNKNOWN_MODEL)   # не голос, але й не згода: див. RFHistory.current
        changes = []
        for tr in tracks:
            if tr.id in self.rf:
                change = self.rf[tr.id].observe(tr.id, t, fresh.get(tr.id, set()))
                if change:
                    changes.append(change)
        return changes

    def identity(self, track_id: int) -> dict[str, Any]:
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

    def forget_idents(self, alive: set[int]) -> None:
        for tid in list(self.idents):
            if tid not in alive:
                del self.idents[tid]
        for tid in list(self.rf):   # окремо: після самих лише неоднозначних сканів історія є, а голосів нема
            if tid not in alive:
                del self.rf[tid]

    # --- пікірування
    def update_dives(self, t: float, tracks: list[Track], ground: GroundFrame | None) -> None:
        """Рахує, скільки сканів поспіль кожна ціль пікірує (стрімко й круто знижується)."""
        alive = set()
        for tr in tracks:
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
            height, ground_known = agl(ground, tr.x)
            if not ground_known:
                height = math.inf   # землі під ціллю не знаємо: попередження про пікірування через це не гасимо
            # зниження (dropped, vz) рахується в спільній системі: рівний політ над пагорбом це не пікірування
            if mature and dropped and _is_diving(float(tr.x[3]), float(tr.x[4]), float(tr.x[5]), height):
                self.dive_scans[tr.id] = self.dive_scans.get(tr.id, 0) + 1
            else:
                self.dive_scans.pop(tr.id, None)
        for tid in set(self.dive_scans) - alive:
            del self.dive_scans[tid]
        for tid in set(self.z_hist) - alive:
            del self.z_hist[tid]
        for tid in set(self.v_hist) - alive:
            del self.v_hist[tid]

    def diving(self, track_id: int) -> bool:
        return self.dive_scans.get(track_id, 0) >= DIVE_SCANS

    # --- зниклі цілі
    def _snapshot(self, tr: Track, t: float, ground: GroundFrame | None, zones: Sequence[Zone]) -> dict[str, Any]:
        ident = self.identity(tr.id)
        zone = highest_zone(zones, tr.x[:3])
        height, ground_known = agl(ground, tr.x)
        return {"id": tr.id, "t": t, "x": float(tr.x[0]), "y": float(tr.x[1]), "z": height, "ttg": time_to_ground(ground, tr.x),
                "vx": float(tr.x[3]), "vy": float(tr.x[4]), "vz": float(tr.x[5]),
                "err": math.sqrt(max(float(tr.P[0, 0] + tr.P[1, 1]), 0.0)), "diving": self.diving(tr.id),
                "alt_known": ground_known and t - tr.kinds["radar"] <= ALT_RADAR_S, "misses": tr.misses, "radar_miss": tr.radar_miss,
                "radar_miss_limit": RADAR_MISS_LIMIT, "max_misses": MAX_MISSES, "age": t - (tr.confirmed_at or t),
                "model_name": ident["model_name"], "side": ident["side"], "level": zone.level if zone else "NONE"}

    def track_losses(self, t: float, confirmed: list[Track], *, down: set[str], sensors: Mapping[str, Sensor],
                     ground: GroundFrame | None, zones: Sequence[Zone], min_age_s: float) -> None:
        """Помічає підтверджені цілі, що щойно зникли з трекера, і зберігає, де їх бачили востаннє.
        Злиття дубліката (поруч є інша ціль) і дуже молоді треки (менше min_age_s: це шум) не рахуємо."""
        conf = {tr.id: tr for tr in confirmed}
        for tid in [i for i in self.snaps if i not in conf]:
            snap = self.snaps.pop(tid)
            if snap["age"] < min_age_s:
                continue
            if any(math.hypot(tr.x[0] - snap["x"], tr.x[1] - snap["y"]) < MERGE_DIST for tr in conf.values()):
                continue   # злито з сусіднім треком, а не втрачено
            self.lost[tid] = {**snap, "reason": loss_reason(snap, sensors_down=bool(down), edge=_near_sensor_edge(snap, sensors))}
        for tid in [i for i, r in self.lost.items() if t - r["t"] > LOST_KEEP_S]:
            del self.lost[tid]
        while len(self.lost) > 20:
            del self.lost[min(self.lost, key=lambda i: self.lost[i]["t"])]
        for tid, tr in conf.items():
            old = self.snaps.get(tid)
            if old is None or tr.misses == 0:
                self.snaps[tid] = self._snapshot(tr, t, ground, zones)   # свіжий вимір: оновлюємо «де бачили востаннє»
            else:   # екстраполяція без вимірів: лишаємо останню виміряну позицію, оновлюємо лише лічильники мовчання
                old["misses"], old["radar_miss"] = tr.misses, tr.radar_miss

    def lost_state(self, t: float) -> list[dict[str, Any]]:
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
