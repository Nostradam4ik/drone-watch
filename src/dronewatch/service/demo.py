"""Демо-джерело: симулятор датчиків, що шле події в Engine тим самим шляхом, що й реальні адаптери."""
import math
import time
from typing import Any

import numpy as np

from dronewatch.fusion.models import Floats, Sensor
from dronewatch.fusion.sim import Target, default_sensors, reference_flight_calibration, simulate, swarm_targets
from dronewatch.service.engine import math_to_compass
from dronewatch.service.occlusion import Buildings

ROOF_MARGIN_M = 5.0   # на скільки метрів над дахом летить дрон, коли під ним будинок
CLIMB_MPS = 8.0       # найбільша швидкість набору/зниження, яку додає підйом над дахом
ROOF_STEP_S = 0.25    # крок вибірки траєкторії: 20 м/с це 5 м за крок, тож вужчий за це будинок не проскочить


def make_sensors() -> list[Sensor]:
    """Датчики з реалістичними спотвореннями (bias, затримки) + калібрування еталонним польотом."""
    sensors = default_sensors(realistic=True)
    for s in sensors:
        s.latency_comp = s.latency          # затримку виміряно PTP/NTP
    reference_flight_calibration(sensors)   # bias з еталонного польоту дрона з GNSS
    return sensors


def to_event(sensor: Sensor, z: Floats, ts: float) -> dict[str, Any]:
    """Внутрішнє вимірювання -> публічний формат події (компасні градуси)."""
    if sensor.kind == "radar":
        return {"sensor_id": sensor.name, "ts": ts, "range_m": float(z[0]),
                "azimuth_deg": math_to_compass(z[1]), "elevation_deg": math.degrees(z[2])}
    return {"sensor_id": sensor.name, "ts": ts, "azimuth_deg": math_to_compass(z[0])}


def lift_over_roofs(target: Target, buildings: Buildings, margin_m: float = ROOF_MARGIN_M,
                    climb_mps: float = CLIMB_MPS, step_s: float = ROOF_STEP_S) -> Target:
    """Та сама траєкторія, але над будинком дрон не нижче даху + margin_m. Підйом плавний (не швидший за climb_mps):
    починається ще до будинку й закінчується після нього; на самому краю між двома відліками запас
    може бути менший на climb_mps * step_s. Без будинку під точкою висота лишається як була, зокрема піке до землі.
    Піке над будинком закінчується на даху. Випадкових чисел немає: шум симуляції не змінюється."""
    ts = np.append(np.arange(target.wp[0, 0], target.wp[-1, 0], step_s), target.wp[-1, 0])
    pts = np.array([target.pos(float(t)) for t in ts])
    lift = np.zeros(len(ts))
    for i, (x, y, z) in enumerate(pts):
        ids = buildings.containing(float(x), float(y))
        if ids:
            lift[i] = max(0.0, max(float(buildings.height[j - 1]) for j in ids) + margin_m - float(z))
    rate = climb_mps * step_s
    for i in range(len(lift) - 2, -1, -1):   # назад: підйом починається заздалегідь
        lift[i] = max(lift[i], lift[i + 1] - rate)
    for i in range(1, len(lift)):            # вперед: зниження після будинку теж не різке
        lift[i] = max(lift[i], lift[i - 1] - rate)
    wp = [(float(t), float(p[0]), float(p[1]), float(p[2] + d)) for t, p, d in zip(ts, pts, lift, strict=True)]
    return Target(target.name, wp, target.model)


RF_MATCH = math.radians(15)       # скільки RF-детекція може відхилятися від справжнього пеленга цілі, щоб це вважалось «її»
RF_AMBIGUITY = math.radians(4)    # дві цілі майже на одному пеленгу: RF-детектор не скаже, чий це сигнал


def rf_model(sensor: Sensor, z: Floats, truth: dict[str, Floats], models: dict[str, str | None]) -> str | None:
    """Модель дрона, чий радіосигнал «почув» RF-детектор у цій детекції: ціль з найближчим пеленгом (однозначно).
    Хибна детекція (випадковий пеленг) зазвичай нікому не збігається й моделі не отримує."""
    ranked = sorted(
        (abs((math.atan2(pos[1] - sensor.pos[1], pos[0] - sensor.pos[0]) - float(z[0]) + math.pi) % (2 * math.pi) - math.pi), name)
        for name, pos in truth.items() if models.get(name))
    if not ranked or ranked[0][0] > RF_MATCH or (len(ranked) > 1 and ranked[1][0] - ranked[0][0] < RF_AMBIGUITY):
        return None
    return models[ranked[0][1]]


class DemoSource:
    def __init__(self, sensors: list[Sensor], seed: int = 1, duration: float = 110.0, dt: float = 0.5,
                 buildings: Buildings | None = None) -> None:
        self.sensors = {s.name: s for s in sensors}
        self.buildings = buildings   # є будинки: дрони летять над дахами (lift_over_roofs); немає: траєкторії як у симуляторі
        self.seed, self.duration, self.dt = seed, duration, dt
        self.restart()

    def restart(self) -> None:
        self.targets = swarm_targets(models=True, dive=True)
        if self.buildings is not None:
            self.targets = [lift_over_roofs(t, self.buildings) for t in self.targets]
        self.models = {tg.name: tg.model for tg in self.targets}
        self.steps = simulate(list(self.sensors.values()), self.targets, duration=self.duration, dt=self.dt, seed=self.seed)
        self.i = 0
        self.started = time.time()
        self.seed += 1  # наступний цикл буде з іншим шумом
        self.finished_at: float | None = None

    def set_sensors(self, sensors: list[Sensor]) -> None:
        """Нова розстановка: симуляцію перераховуємо з початку, бо детекції залежать від позицій і дальностей датчиків."""
        self.sensors = {s.name: s for s in sensors}
        self.restart()

    def poll(self) -> tuple[list[dict[str, Any]], dict[str, Floats], bool]:
        """Повертає (події, істина) для всіх кроків симуляції, час яких уже настав; None коли цикл завершено."""
        elapsed = time.time() - self.started
        events: list[dict[str, Any]] = []
        truth: dict[str, Floats] = {}
        while self.i < len(self.steps) and self.steps[self.i][0] <= elapsed:
            _, dets, truth = self.steps[self.i]
            for n, z in dets:
                ev = to_event(self.sensors[n], z, time.time())
                if self.sensors[n].label == "rf" and (model := rf_model(self.sensors[n], z, truth, self.models)):
                    ev["drone_model"] = model   # RF-детектор протоколів упізнав модель
                events.append(ev)
            events += [{"sensor_id": n, "heartbeat": True} for n in self.sensors]  # реальні датчики теж так звітують
            self.i += 1
        if self.i >= len(self.steps):
            if self.finished_at is None:
                self.finished_at = time.time()
            return events, truth, time.time() - self.finished_at > 4.0
        return events, truth, False
