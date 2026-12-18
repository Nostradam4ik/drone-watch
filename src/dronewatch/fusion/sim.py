"""Симулятор: траєкторії цілей, шум датчиків, пропуски, хибні детекції, bias і затримки."""
from collections.abc import Sequence
from typing import Any, Literal

import numpy as np

from dronewatch.fusion import detection
from dronewatch.fusion.models import Floats, Sensor

Waypoints = Sequence[Sequence[float | np.floating[Any]]]   # (час, x, y, z)
Step = tuple[float, list[tuple[str, Floats]], dict[str, Floats]]   # (час, детекції (датчик, вимірювання), істинні позиції)


def default_sensors(realistic: bool = False) -> list[Sensor]:
    """realistic=True додає те, чого не вистачало ідеальному сценарію:
    систематичну похибку (bias, її трекер не знає) і затримку датчиків (час мітки не збігається з часом вимірювання)."""
    sensors = [
        Sensor("radar1", "radar", (0, 0, 0), (5.0, np.radians(0.7), np.radians(1.5)), 0.90, 1500, 0.5, "radar"),
        Sensor("rf1", "bearing", (400, -300, 0), (np.radians(5),), 0.70, 1800, 0.3, "rf"),
        Sensor("ac1", "bearing", (-300, 200, 0), (np.radians(10),), 0.60, 700, 0.3, "acoustic"),
    ]
    if realistic:
        sensors[0].bias = np.array([8.0, np.radians(1.0), np.radians(0.5)])  # радар трохи «довертає» і мірить далі
        sensors[0].latency = 0.1
        sensors[1].bias = np.array([np.radians(3.0)])
        sensors[1].latency = 0.3
        sensors[2].bias = np.array([np.radians(-4.0)])
        sensors[2].latency = 0.2  # акустика: лише обробка; час проходження звуку симулятор рахує сам (Sensor.prop_speed)
    sensors[0].type_id = "radar-mid"
    return sensors


# Палітра датчиків для розстановки на карті. sigma: радар (м, градуси азимут, градуси елевація) або (градуси,) для пеленгових.
SENSOR_TYPES: dict[str, dict[str, Any]] = {
    "radar-long": {"name": "Радар дальній", "kind": "radar", "label": "radar", "max_range": 3000.0,
                   "sigma": (10.0, 1.2, 2.5), "pd": 0.85, "clutter": 0.7},
    "radar-mid": {"name": "Радар середній", "kind": "radar", "label": "radar", "max_range": 1500.0,
                  "sigma": (5.0, 0.7, 1.5), "pd": 0.90, "clutter": 0.5},
    "radar-short": {"name": "Радар ближній (точний)", "kind": "radar", "label": "radar", "max_range": 800.0,
                    "sigma": (2.0, 0.4, 0.8), "pd": 0.95, "clutter": 0.3},
    # Узагальнений секторний радар (не конкретна модель): параметри як у середнього, але дивиться лише в сектор 120°
    "radar-sector": {"name": "Радар секторний 120°", "kind": "radar", "label": "radar", "max_range": 1500.0,
                     "sigma": (5.0, 0.7, 1.5), "pd": 0.90, "clutter": 0.5, "fov_deg": 120.0},
    "rf": {"name": "RF-детектор", "kind": "bearing", "label": "rf", "max_range": 1800.0, "sigma": (5.0,), "pd": 0.70, "clutter": 0.3},
    "acoustic": {"name": "Акустичний", "kind": "bearing", "label": "acoustic", "max_range": 700.0, "sigma": (10.0,), "pd": 0.60,
                 "clutter": 0.3},
}


# Реальні моделі. Правило: кожен параметр симуляції (max_range, fov, sigma, pd, clutter) або підтверджений даташитом (known),
# або чесно позначений припущенням (assumed): жодного мовчки вигаданого числа. sigma_range окремо, бо даташит може давати кутову
# точність без точності по дальності. Що виробник вказав, але симуляція не моделює, лежить в extra. Файли даташитів лежать в
# docs/datasheets (перевіряє tests/test_catalog.py), а max_range це ДАЛЬНІСТЬ ВИЯВЛЕННЯ МАЛОГО ДРОНА з даташита, не технічна дальність.
_DOCS = "docs/datasheets/"
_ROBIN = {"vendor": "Robin Radar Systems", "sources": ["https://www.robinradar.com/hubfs/IRIS%20product%20sheet%20042026.pdf"],
          "files": [_DOCS + "robin-iris-product-sheet-2026-04.pdf"]}
_ECHO = {"vendor": "Echodyne", "sources": ["https://www.echodyne.com/radar-systems/echoguard"],
         "files": [_DOCS + "echodyne-echoguard.pdf"]}
_BLIGHTER = {"vendor": "Blighter Surveillance Systems", "sources": ["https://blighter.com/wp-content/uploads/2025/10/blighter-a400-series-radars-datasheet-bss-1311.pdf"],
             "files": [_DOCS + "blighter-a400-series.pdf"]}
_BLIGHTER_COMMON = {
    "assumed": ["sigma", "sigma_range", "pd", "clutter"],
    "extra": ["технічна дальність 20 км; дальність за ЕПР: 0,01 м² 2,73 км, 0,1 м² 4,87 км, 10 м² 15,4 км",
              "інші антени: W20S розширена 30°, M10S 10° або 15° (vfov_deg у конфігу); куди дивиться промінь, даташит не каже: "
              "нахил задається при встановленні (tilt_deg), є опційна система нахилу BRTS Mk 2",
              "скан 90° за 1,0 с; Ku-діапазон; хибна тривога 1 на добу (регулюється)",
              "точність (дальність, кути) в даташиті не вказана"]}

SENSOR_TYPES |= {
    "robin-iris": {
        "name": "Robin Radar IRIS", "kind": "radar", "label": "radar", "max_range": 3100.0,
        "sigma": (0.6, 0.75, 1.0), "pd": 0.90, "clutter": 0.5, "vfov_deg": 60.0,
        "real": {**_ROBIN, "model": "IRIS (стандартний режим)",
                 "known": {"max_range": "3,1 км для мікродрона 0,9 кг (клас C1); інші класи див. нижче", "fov": "360° по азимуту",
                           "vfov": "60° по куту місця (куди дивиться промінь, даташит не каже: нахил задається при встановленні)",
                           "sigma": "дальність 0,6 м, азимут 0,6-0,75°, кут місця 1° (в даташиті «accuracy», трактуємо як 1σ)"},
                 "assumed": ["pd", "clutter"],
                 "extra": ["виявлення за класами: нано 0,25 кг 1,1 км; мікро 0,9 кг 3,1 км; міні 2,9 кг 3,7 км; малі 52 кг (Шахед) 7,6 км",
                           "технічна дальність 5 км, у режимі LRM 12 км (дальності виявлення в LRM не опубліковані)",
                           "оновлення 1 с (30 об/хв)",
                           "мікродоплер + нейромережа: класифікація квадрокоптера, літака, птаха (не моделюється)"],
                 "note": "Дальності виявлення з таблиці даташита; він називає їх орієнтовними для типових видимості, завад і погоди."}},
    "echodyne-echoguard": {
        "name": "Echodyne EchoGuard", "kind": "radar", "label": "radar", "max_range": 1000.0,
        "sigma": (2.0, 1.0, 1.5), "pd": 0.90, "clutter": 0.5, "fov_deg": 120.0, "vfov_deg": 80.0,
        "real": {**_ECHO, "model": "EchoGuard (MESA, K-діапазон)",
                 "known": {"max_range": "більше 1 км для DJI Phantom 4 (нижня межа)", "fov": "120° по азимуту",
                           "vfov": "80° по куту місця (нахил регулюється на кріпленні, задається при встановленні)",
                           "sigma": "азимут менше 1°, кут місця менше 1,5° (верхні межі з даташита)"},
                 "assumed": ["sigma_range", "pd", "clutter"],
                 "extra": ["більше 1,4 км для Matrice 600; людина більше 2,2 км; авто більше 3,5 км",
                           "технічна дальність 6 км; оновлення треку 10 Гц; до 20 треків одночасно",
                           "точність по дальності в даташиті не вказана"],
                 "note": "«Менше 1°» і «більше 1 км» це межі, а не виміряні значення: реальна поведінка може відрізнятися."}},
    "blighter-a422": {
        "name": "Blighter A422 (180°)", "kind": "radar", "label": "radar", "max_range": 3000.0,
        "sigma": (5.0, 0.7, 1.5), "pd": 0.90, "clutter": 0.5, "fov_deg": 180.0, "vfov_deg": 20.0,
        "real": {**_BLIGHTER, **_BLIGHTER_COMMON, "model": "A422, сектор 180°",
                 "known": {"max_range": "дрони DJI Phantom: від 10 м до понад 3 км (нижня межа)", "fov": "180° по азимуту",
                           "vfov": "20° по куту місця (антени W20S, стандартне покриття)"},
                 "note": "Точність у даташиті не вказана: sigma, виявлення й хибні спрацювання взято за припущенням."}},
    "blighter-a402": {
        "name": "Blighter A402 (90°)", "kind": "radar", "label": "radar", "max_range": 3000.0,
        "sigma": (5.0, 0.7, 1.5), "pd": 0.90, "clutter": 0.5, "fov_deg": 90.0, "vfov_deg": 20.0,
        "real": {**_BLIGHTER, **_BLIGHTER_COMMON, "model": "A402, сектор 90°",
                 "known": {"max_range": "дрони DJI Phantom: від 10 м до понад 3 км (нижня межа)", "fov": "90° по азимуту",
                           "vfov": "20° по куту місця (антени W20S, стандартне покриття)"},
                 "note": "Точність у даташиті не вказана: sigma, виявлення й хибні спрацювання взято за припущенням."}},
}


def make_sensor(type_id: str, name: str, x: float, y: float, heading_deg: float = 0.0, height: float = 0.0,
                tilt_deg: float = 0.0) -> Sensor:
    """Датчик із палітри в точці (x, y) метрів. Ідеальний: без зсуву й затримки (їх задають лише вбудовані датчики демо).
    heading_deg: куди він дивиться, компасні градуси (північ = 0, схід = 90); має значення лише для секторних типів.
    height: висота над землею, м (для лінії видимості; сам трекер її не використовує).
    tilt_deg: нахил осі вертикального променя, градуси вгору від горизонту (параметр встановлення: даташити його не дають)."""
    p = SENSOR_TYPES[type_id]
    sigma = (p["sigma"][0], *np.radians(p["sigma"][1:])) if p["kind"] == "radar" else (np.radians(p["sigma"][0]),)
    s = Sensor(name, p["kind"], (x, y, height), sigma, p["pd"], p["max_range"], p["clutter"], p["label"])
    s.type_id = type_id
    s.fov = np.radians(p.get("fov_deg", 360.0))
    s.heading = np.radians(90.0 - heading_deg)   # компас -> математичний кут
    s.vfov = np.radians(p.get("vfov_deg", 180.0))
    s.tilt = np.radians(tilt_deg)
    return s


class Target:
    """Рух по вершинах [(t, x, y, z), ...] з лінійною інтерполяцією: різкі повороти = маневри.
    kind='bird': птах, його бачить лише радар (див. bird_targets)."""

    def __init__(self, name: str, waypoints: Waypoints | Floats, model: str | None = None, *, kind: Literal["drone", "bird"] = "drone",
                 rel: float | None = None, loud: float = 1.0, radio: float = 1.0) -> None:
        self.name = name
        self.model = model   # ключ моделі з service/catalog.py, яку «розпізнає» RF-датчик; None = без ідентифікації
        self.kind = kind
        # відносна помітність для радара (клас розміру); без моделі: еталонний дрон
        self.rel = detection.rel_of(model) if rel is None else rel
        # що дрон випромінює, відносно еталонного (на нього відкалібровані max_range і pd мікрофона й RF-детектора):
        # loud: потужність звуку (0,1 = на 10 дБ тихіше); radio: потужність радіо (0 = без радіо, наприклад керування по оптоволокну)
        self.loud, self.radio = loud, radio
        self.wp = np.array(waypoints, float)

    def emit_for(self, s: Sensor) -> float:
        """Що з випромінювання дрона чує датчик s: звук мікрофон, радіо RF-детектор; радару це байдуже (1)."""
        return {"acoustic": self.loud, "rf": self.radio}.get(s.label, 1.0)

    def active(self, t: float) -> bool:
        return self.wp[0, 0] <= t <= self.wp[-1, 0]

    def pos(self, t: float) -> Floats:
        return np.array([np.interp(t, self.wp[:, 0], self.wp[:, k]) for k in (1, 2, 3)])


def default_targets() -> list[Target]:
    return [
        # A: пролітає через зону з поворотом
        Target("A", [(0, -900, 500, 80), (35, -300, 150, 80), (50, 100, 100, 90), (90, 700, -200, 90)]),
        # B: підлітає, зависає, потім різко йде геть
        Target("B", [(10, 600, 700, 60), (35, 250, 250, 60), (60, 250, 250, 60), (80, 800, 600, 120)]),
        # C: низький і повільний, лише з середини сценарію
        Target("C", [(40, -500, -400, 30), (90, -50, -100, 30)]),
    ]


# Склад роя для демо: суміш ворожих, своїх і цивільних (ключі з service/catalog.py)
SWARM_MODELS = ["geran-2", "orlan-10", "leleka-100", "lancet-3", "anafi-usa", "dji-mini-4", "furia", "zala-421"]


def swarm_targets(n: int = 8, seed: int = 7, models: bool = False, dive: bool = False) -> list[Target]:
    """Рій: n дронів входять із різних боків колами радіусом ~800 м, перетинають центр і вилітають.
    Шляхи перетинаються, тож у тріангуляції пеленгів неминуче з'являються «примарні» перетини.
    models: призначити кожному модель; dive: перший дрон наприкінці йде в пікірування до землі (кінцева фаза атаки)."""
    rng = np.random.default_rng(seed)
    targets = []
    for k in range(n):
        ang = 2 * np.pi * k / n + rng.uniform(-0.2, 0.2)
        start = 800 * np.array([np.cos(ang), np.sin(ang)])
        aim = rng.uniform(-150, 150, 2)           # точка, повз яку летить
        end = aim + (aim - start) * rng.uniform(0.8, 1.1)
        alt = rng.uniform(40, 120)
        t0 = 2.0 * k
        speed = rng.uniform(14, 20)
        t1 = t0 + np.linalg.norm(aim - start) / speed
        t2 = t1 + np.linalg.norm(end - aim) / speed
        end_alt = alt + rng.uniform(-20, 20)   # викликається завжди, щоб послідовність ГВЧ (а отже й інші цілі) не змінювалась
        wp = [(t0, *start, alt), (t1, *aim, alt), (t2, *end, end_alt)]
        if dive and k == 0:   # за 75% другого плеча пікірує до землі
            td = t1 + 0.75 * (t2 - t1)
            wp = [(t0, *start, alt), (t1, *aim, alt), (td, *(aim + 0.75 * (end - aim)), alt), (t2, *end, 0.0)]
        targets.append(Target(f"S{k}", wp, SWARM_MODELS[k % len(SWARM_MODELS)] if models else None))
    return targets


# Птахи: головне джерело хибних тривог протидронового радара. Радар бачить птаха так само, як дрон, бо їхні ЕПР одного
# порядку, а RF-детектор і акустика птаха не чують (він не випромінює радіо й не гуде пропелерами). Як і в каталозі датчиків,
# кожне число або виміряне (known), або чесно позначене припущенням (assumed).
BIRD_REF_RCS = 0.01   # м², ЕПР еталонного дрона (rel = 1, мікро 0,9 кг): порядок DJI Phantom з вимірювань нижче; припущення
BIRD: dict[str, Any] = {
    "rcs_m2": (0.001, 0.1),         # лог-рівномірно: від горобця до мартина
    "speed_ms": (8.0, 20.0),        # повітряна швидкість транзитного польоту
    "alt_m": (10.0, 150.0),
    "flock": (1, 5),                # птахів у групі (рівномірно)
    "spacing_m": (10.0, 30.0),      # відстань між сусідами в зграї
    "turn_deg_s": 4.0,              # σ блукання курсу за секунду: птах летить не по лінійці
    "circling_share": 0.2,          # частка груп, що кружляють над точкою (мартини, хижі на висхідних потоках), а потім сідають
    "circle_radius_m": (30.0, 90.0),
    "circle_speed_ms": (7.0, 11.0),
    "circle_s": (60.0, 300.0),
    "wind_ms": (0.0, 3.0),          # знос кола вітром
    "known": {"rcs_m2": "ЕПР птахів і малих дронів перекриваються (X-діапазон: голуб ≈0,001-0,01 м², DJI Phantom ≈0,01-0,02 м², "
                        "малі дрони 0,001-0,1 м²); за самою ЕПР їх не розрізнити",
              "speed_ms": "середні повітряні швидкості видів 8-23 м/с (радарні вимірювання 138 видів); 8-20 м/с тут: місцеві "
                          "перельоти повільніші за міграцію"},
    "assumed": ["rcs_m2 (розподіл)", "alt_m", "flock", "spacing_m", "turn_deg_s", "circling_share", "circle_radius_m",
                "circle_speed_ms", "circle_s", "wind_ms", "густота (груп за годину): її треба порахувати на місці"],
    "sources": ["https://discovery.ucl.ac.uk/id/eprint/1492763/1/Radar_2016_Birds_Paper_Final_Draft.pdf",
                "https://pmc.ncbi.nlm.nih.gov/articles/PMC1914071 (Alerstam et al. 2007, швидкості 138 видів)",
                "Bruderer & Boldt 2001, Ibis 143: 178-204 (швидкості 139 видів)"],
}
BIRD_STEP_S = 1.0     # крок вершин шляху птаха
BIRD_MAX_S = 1800.0   # транзитний птах, що закружляв і не вилетів, зникає за стільки секунд (сів)


def _bird_transit(rng: np.random.Generator, t0: float, radius: float) -> Floats:
    """Транзит: входить із краю кола radius, летить у бік випадкової точки всередині, курс і швидкість трохи блукають,
    зникає, коли вилетить за коло. Вершини (t, x, y, z)."""
    a = rng.uniform(-np.pi, np.pi)
    p = 1.05 * radius * np.array([np.cos(a), np.sin(a)])
    aim = 0.7 * radius * np.sqrt(rng.uniform()) * np.array([np.cos(b := rng.uniform(-np.pi, np.pi)), np.sin(b)])
    head = float(np.arctan2(*(aim - p)[::-1]))
    v, z = rng.uniform(*BIRD["speed_ms"]), rng.uniform(*BIRD["alt_m"])
    wp, t = [(t0, p[0], p[1], z)], t0
    while t - t0 < BIRD_MAX_S:
        head += np.radians(BIRD["turn_deg_s"]) * np.sqrt(BIRD_STEP_S) * rng.normal()
        step = v * (1 + 0.05 * rng.normal()) * BIRD_STEP_S
        p = p + step * np.array([np.cos(head), np.sin(head)])
        z = float(np.clip(z + 0.5 * rng.normal(), 5.0, 200.0))
        t += BIRD_STEP_S
        wp.append((t, p[0], p[1], z))
        if np.linalg.norm(p) > 1.1 * radius:
            break
    return np.array(wp)


def _bird_circling(rng: np.random.Generator, t0: float, radius: float) -> Floats:
    """Кружляння над точкою всередині кола radius зі зносом вітром і повільним набором висоти, потім птах сідає (зникає)."""
    c = 0.8 * radius * np.sqrt(rng.uniform()) * np.array([np.cos(b := rng.uniform(-np.pi, np.pi)), np.sin(b)])
    rc, v, dur = rng.uniform(*BIRD["circle_radius_m"]), rng.uniform(*BIRD["circle_speed_ms"]), rng.uniform(*BIRD["circle_s"])
    w = rng.uniform(*BIRD["wind_ms"]) * np.array([np.cos(d := rng.uniform(-np.pi, np.pi)), np.sin(d)])
    phi, z0, climb = rng.uniform(-np.pi, np.pi), rng.uniform(30.0, BIRD["alt_m"][1]), rng.uniform(0.0, 1.0)
    ts = np.arange(0.0, dur + 1e-9, BIRD_STEP_S)
    ang = phi + rng.choice([-1.0, 1.0]) * v / rc * ts
    xy = c + np.outer(ts, w) + rc * np.column_stack([np.cos(ang), np.sin(ang)])
    return np.column_stack([t0 + ts, xy, np.minimum(z0 + climb * ts, 300.0)])


def bird_targets(duration: float, per_hour: float, radius: float = 1600.0, seed: int = 1) -> list[Target]:
    """Птахи за `duration` секунд: групи (поодинокі птахи й зграї) прилітають пуассонівським потоком `per_hour` груп на годину
    в коло радіуса `radius` м навколо (0, 0). Частина груп кружляє (BIRD["circling_share"]), решта летить транзитом.
    Члени зграї летять тим самим шляхом зі сталим зсувом; ЕПР у кожного своя, помітність rel = ЕПР / BIRD_REF_RCS.
    Генератор випадкових чисел свій: той самий seed дає тих самих птахів, хоч би що ще було в сценарії."""
    rng = np.random.default_rng(seed)
    out: list[Target] = []
    log_rcs = np.log(BIRD["rcs_m2"])
    for g in range(int(rng.poisson(max(per_hour, 0.0) * duration / 3600.0))):
        t0 = rng.uniform(0.0, duration)
        path = _bird_circling(rng, t0, radius) if rng.random() < BIRD["circling_share"] else _bird_transit(rng, t0, radius)
        lo, hi = BIRD["flock"]
        for m in range(int(rng.integers(lo, hi + 1))):
            wp = path.copy()
            if m:   # сусіди в зграї: сталий зсув, далі від ведучого ті, хто в хвості
                d = rng.uniform(*BIRD["spacing_m"]) * np.sqrt(m)
                a = rng.uniform(-np.pi, np.pi)
                wp[:, 1:] += (d * np.cos(a), d * np.sin(a), rng.uniform(-5.0, 5.0))
                wp[:, 3] = np.maximum(wp[:, 3], 5.0)
            rcs = float(np.exp(rng.uniform(*log_rcs)))
            out.append(Target(f"B{g}.{m}", wp, kind="bird", rel=rcs / BIRD_REF_RCS))
    return out


def emission_time(tg: Target, s: Sensor, heard: float) -> float:
    """Коли ціль випромінила сигнал, що долетів до датчика в мить heard: t = heard - |pos(t) - датчик| / c (ітераціями; ціль
    повільніша за звук, тож вони збігаються)."""
    t = heard
    for _ in range(8):
        t = heard - float(np.linalg.norm(tg.pos(t) - s.pos)) / s.prop_speed
    return t


def simulate(sensors: list[Sensor], targets: list[Target], duration: float = 90.0, dt: float = 0.5, seed: int = 1) -> list[Step]:
    """Повертає список (t, [(sensor_name, z), ...], {target: pos}) у порядку часу."""
    rng = np.random.default_rng(seed)
    out = []
    for t in np.arange(0, duration + 1e-9, dt):
        truth = {tg.name: tg.pos(t) for tg in targets if tg.active(t)}
        dets = []
        for s in sensors:
            for tg in targets:
                tm = t - s.latency  # вимірювання зроблене раніше, але мітка часу = t
                if s.prop_speed:    # звук: чуємо те, що дрон випромінив, коли був там, звідки звук іще мав долетіти
                    tm = emission_time(tg, s, tm)
                emit = tg.emit_for(s)
                if not tg.active(tm) or (tg.kind == "bird" and s.kind != "radar") or emit <= 0:   # птаха чує лише радар
                    continue
                pos = tg.pos(tm)
                dist = float(np.linalg.norm(pos - s.pos))
                # ймовірність і шум за відстанню, розміром і випромінюванням дрона (fusion.detection); виклики ГВЧ ті самі,
                # що зі сталою pd. Тихіший дрон чутно рідше й ближче; далі за max_range датчик не чує нікого.
                if dist > s.max_range or not s.in_beam(pos) or rng.random() > s.pd_at(dist, tg.rel, emit):
                    continue
                z = s.h(np.concatenate([pos, np.zeros(3)])) + s.bias + rng.normal(0, s.sigma_at(dist, tg.rel, emit))
                dets.append((s.name, z))
            for _ in range(rng.poisson(s.clutter_rate)):  # хибні детекції (птахи, відбиття, вітер)
                az = rng.uniform(-np.pi, np.pi) if s.fov >= 2 * np.pi - 1e-9 else rng.uniform(s.heading - s.fov / 2, s.heading + s.fov / 2)
                if s.kind == "radar":   # порядок викликів ГВЧ той самий, що й без променя: старі сценарії не зсуваються
                    r, el = rng.uniform(50, s.max_range), rng.uniform(0, 0.5)
                    if s.vfov < np.pi - 1e-9:   # хибна відмітка теж приходить із променя: розтягуємо ту саму частку на промінь
                        lo, hi = s.elevation_limits()
                        el = lo + (hi - lo) * el / 0.5
                    z = np.array([r, az, el])
                else:
                    z = np.array([az])
                dets.append((s.name, z))
        rng.shuffle(dets)
        out.append((t, dets, truth))
    return out


def reference_flight_calibration(sensors: list[Sensor], seed: int = 999, radius: float = 300.0, speed: float = 15.0) -> None:
    """Калібрування еталонним дроном: він летить колом навколо об'єкта, його позиція відома з GNSS (Remote ID).
    Медіана нев'язок «вимірювання мінус очікуване з істинної позиції» дає bias кожного датчика, радара теж.
    Політ колом усереднює вплив затримки: вона зсуває вимірювання то в один бік, то в протилежний."""
    n = 24
    period = 2 * np.pi * radius / speed
    wp = [(period * k / n, radius * np.cos(2 * np.pi * k / n), radius * np.sin(2 * np.pi * k / n), 70.0) for k in range(n + 1)]
    ref = Target("REF", wp)
    saved = {s.name: s.clutter_rate for s in sensors}
    for s in sensors:
        s.clutter_rate = 0.0  # на калібруванні ефір чистий
    data = simulate(sensors, [ref], duration=period, seed=seed)
    for s in sensors:
        s.clutter_rate = saved[s.name]
        res = []
        for _, dets, truth in data:
            if "REF" not in truth:
                continue
            expected = s.h(np.concatenate([truth["REF"], np.zeros(3)]))
            for name, z in dets:
                if name == s.name:
                    res.append(s.residual(z, expected))
        if res:
            s.bias_est = np.median(np.array(res), axis=0)
