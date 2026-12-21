"""Рух цілей, ближчий до справжнього, ніж ламана з однаковими 14-20 м/с: крейсерська швидкість моделі, поворот по дузі
з обмеженим креном, гальмування й зависання мультикоптерів, пориви вітру.

Як і в каталозі датчиків, кожне число має походження: або джерело, або чесне «припущення». Швидкості взяті з відкритих
довідників і преси (вторинні джерела, між собою розходяться на десятки відсотків), а не з вимірювань. Крени, час
зависання й сила поривів припущені: їх варто замінити даними з журналу справжнього польоту."""
from typing import Any

import numpy as np

from dronewatch.fusion.detection import SIZES
from dronewatch.fusion.models import Floats
from dronewatch.fusion.sim import Target, swarm_targets

G = 9.80665   # м/с²

# cruise_ms: крейсерська повітряна швидкість; bank_deg: найбільший крен (нахил) у повороті й при гальмуванні (припущення
# для всіх); hover: чи вміє зависати.
_PLANE, _COPTER = {"bank_deg": 30.0, "hover": False}, {"bank_deg": 25.0, "hover": True}
FLIGHT: dict[str, dict[str, Any]] = {
    "geran-2": {**_PLANE, "cruise_ms": 50.0, "source": "https://www.rferl.org/a/32091316.html (185 км/год; інші: 150-185)"},
    "orlan-10": {**_PLANE, "cruise_ms": 30.0, "source": "https://www.globalmilitary.net/aircraft/orlan-10 (110 км/год; інші: 90-120)"},
    "lancet-3": {**_PLANE, "cruise_ms": 30.0,   # пікірування до 300 км/год тут не моделюється
                 "source": "https://news.cgtn.com/news/2021-04-27/Russia-s-loitering-munition-Lancet-3-in-60-seconds-ZNJjJSypUs/index.html "
                           "(110 км/год; інші: 80-110)"},
    "leleka-100": {**_PLANE, "cruise_ms": 19.0, "source": "https://en.wikipedia.org/wiki/DeViRo_Leleka-100 (60-70 км/год)"},
    "furia": {**_PLANE, "cruise_ms": 18.0, "source": "https://en.wikipedia.org/wiki/Athlon_Avia_A1-CM_Furia (65 км/год)"},
    "zala-421": {**_PLANE, "cruise_ms": 18.0,
                 "source": "https://www.strategypage.com/htmw/htairfo/20160719.aspx (421-16EM: крейсерська 65, найбільша 110 км/год)"},
    "anafi-usa": {**_COPTER, "cruise_ms": 12.0, "source": "припущення: нижче за найбільші 14,7 м/с з "
                  "https://www.parrot.com/en/drones/anafi-usa/technical-specifications"},
    "dji-mini-4": {**_COPTER, "cruise_ms": 12.0, "source": "https://www.dji.com/mini-4-pro/specs (режим N: 12 м/с, S: 16 м/с)"},
}
HOVER_S = 15.0       # припущення: стільки мультикоптер висить і дивиться
TURN_DEG = (40.0, 90.0)   # припущення: на скільки ціль змінює курс біля точки інтересу
GUST_TAU_S = 3.0     # припущення: час кореляції поривів
GUST_RETURN_S = 5.0  # припущення: за скільки автопілот повертає на шлях після пориву
PATH_DT = 0.2        # крок вершин шляху, с


def flight_path(start: Floats, via: Floats, *, turn_deg: float, speed: float, bank_deg: float, leg_out: float, t0: float = 0.0,
                smooth: bool = True, hover_s: float = 0.0) -> Floats:
    """Вершини (t, x, y, z) горизонтального польоту: від start до via, поворот на turn_deg (плюс = ліворуч), ще leg_out метрів.
    smooth: поворот по дузі радіуса v² / (g·tg крен), яка зрізає вершину; інакше миттєвий злам (стара поведінка).
    hover_s > 0: загальмувати до зупинки в via, провисіти стільки секунд, розігнатися новим курсом."""
    p0, p1 = np.asarray(start, float)[:2], np.asarray(via, float)[:2]
    leg_in = float(np.linalg.norm(p1 - p0))
    h0 = float(np.arctan2(*(p1 - p0)[::-1]))
    delta = np.radians(turn_deg)
    u0, u1 = np.array([np.cos(h0), np.sin(h0)]), np.array([np.cos(h0 + delta), np.sin(h0 + delta)])
    limit = G * np.tan(np.radians(bank_deg))

    if hover_s > 0:
        brake_s = speed / limit
        brake_m = speed * brake_s / 2
        if brake_m > min(leg_in, leg_out):
            raise ValueError("плече коротше за гальмівний шлях")
        a, b = (leg_in - brake_m) / speed, brake_s          # крейсер, гальмування
        c, d = hover_s, (leg_out - brake_m) / speed          # зависання, крейсер після розгону
        marks = np.cumsum([0.0, a, b, c, b, d])

        def position(t: float) -> Floats:
            if t <= marks[1]:
                return p0 + u0 * speed * t
            if t <= marks[2]:
                k = t - marks[1]
                return p0 + u0 * (leg_in - brake_m + speed * k - limit * k * k / 2)
            if t <= marks[3]:
                return p1
            if t <= marks[4]:
                k = t - marks[3]
                return p1 + u1 * (limit * k * k / 2)
            return p1 + u1 * (brake_m + speed * (t - marks[4]))
    else:
        radius = speed**2 / limit
        cut = radius * np.tan(abs(delta) / 2) if smooth else 0.0   # скільки дуга забирає від кожного плеча
        if cut > min(leg_in, leg_out):
            raise ValueError("плече коротше, ніж потрібно для повороту з таким креном")
        arc = radius * abs(delta) if smooth else 0.0
        s1, s2 = leg_in - cut, leg_in - cut + arc
        marks = np.array([0.0, s1, s2, s2 + leg_out - cut]) / speed
        side = np.sign(delta)
        entry = p0 + u0 * s1
        centre = entry + radius * side * np.array([-u0[1], u0[0]])

        def position(t: float) -> Floats:
            s = speed * t
            if s <= s1:
                return p0 + u0 * s
            if s < s2:
                phi = side * (s - s1) / radius
                rot = np.array([[np.cos(phi), -np.sin(phi)], [np.sin(phi), np.cos(phi)]])
                return centre + rot @ (entry - centre)
            return p1 + u1 * (cut + s - s2)

    grid = np.arange(0.0, marks[-1], PATH_DT)
    grid = grid[np.abs(grid[:, None] - marks[None, :]).min(axis=1) > 1e-3]   # злами й кінці беремо точно
    ts = np.union1d(grid, marks)
    xy = np.array([position(float(t)) for t in ts])
    return np.column_stack([t0 + ts, xy, np.full(len(ts), float(np.asarray(start)[2]))])


def _gusts(wp: Floats, sigma_ms: float, rng: np.random.Generator) -> Floats:
    """Пориви: швидкість вітру блукає (Орнштейн-Уленбек, σ = sigma_ms), автопілот повертає на шлях, тож зсув не росте без меж."""
    out = wp.copy()
    wind, off = np.zeros(3), np.zeros(3)
    scale = np.array([1.0, 1.0, 0.5])   # по вертикалі пориви слабші (припущення)
    for i in range(1, len(wp)):
        dt = float(wp[i, 0] - wp[i - 1, 0])
        keep = np.exp(-dt / GUST_TAU_S)
        wind = keep * wind + sigma_ms * np.sqrt(1 - keep**2) * scale * rng.normal(size=3)
        off = off + (wind - off / GUST_RETURN_S) * dt
        out[i, 1:] += off
    return out


def maneuver_targets(n: int = 8, seed: int = 7, *, real_speed: bool = True, smooth: bool = True, hover: bool = True,
                     gust_ms: float = 1.0) -> list[Target]:
    """Рій із маневрами: старт і точка прольоту ті самі, що в swarm_targets, але біля точки кожен змінює курс.
    Прапорці вимикають по одному фактору, щоб заміряти його вплив; випадкові числа від них не залежать.
    real_speed: швидкість моделі (FLIGHT), інакше ті самі 14-20 м/с, що в рої; smooth: дуга замість зламу;
    hover: мультикоптери зависають біля точки; gust_ms: σ поривів, м/с (0 = штиль)."""
    rng = np.random.default_rng(seed + 1000)
    out = []
    for k, base in enumerate(swarm_targets(n, seed, models=True)):
        assert base.model is not None
        profile = FLIGHT[base.model]
        (t0, *start), (t1, *via), (_, *end) = base.wp
        turn = float(rng.choice([-1.0, 1.0]) * rng.uniform(*TURN_DEG))
        speed = profile["cruise_ms"] if real_speed else float(np.linalg.norm(np.subtract(via, start)) / (t1 - t0))
        wp = flight_path(np.array(start), np.array(via), turn_deg=turn, speed=speed, bank_deg=profile["bank_deg"],
                         leg_out=float(np.linalg.norm(np.subtract(end, via))), t0=float(t0), smooth=smooth,
                         hover_s=HOVER_S if hover and profile["hover"] else 0.0)
        if gust_ms > 0:
            wp = _gusts(wp, gust_ms, np.random.default_rng((seed, k)))
        out.append(Target(base.name, wp, base.model))
    return out


# FPV-квадрокоптер усередині кільцевого крила (з'явився на фронті 2026 року). Відкрито відомо мало: конструкція, серійне
# виробництво й дальність до ~50 км зі слів радіоексперта Сергія «Флеша» Бескрестнова; джерела розходяться навіть у назві
# (KVS чи «Князь Вещий Олег»). Чи він тихіший, ніж звичайний квадрокоптер, і чим керується (радіо чи оптоволокно), не
# підтверджено, тому сценарій не вгадує: гучність (quiet_db), радіо (fiber) і клас розміру для радара (size) задаються явно,
# а стенд (service.ring_bench) проганяє їх сіткою. Решта чисел нижче припущення, вони перелічені в "assumed".
RING: dict[str, Any] = {
    "cruise_ms": 25.0,          # 90 км/год: звичайний для FPV крейсер; швидкості цього дрона джерела не дають
    "alt_m": (30.0, 100.0),     # висота заходу
    "dive_m": 150.0,            # за скільки метрів до точки удару (по горизонталі) переходить у пікірування до землі
    "start_m": 3000.0,          # звідки починається захід: далі, ніж бачить будь-який датчик стенда
    "aim_m": 150.0,             # точка удару не далі від об'єкта (0, 0)
    "stagger_s": 20.0,          # дрони заходять один за одним
    "known": {"range": "до ~50 км, серійне виробництво (Бескрестнов, через Українську правду)",
              "shape": "квадрокоптер усередині кільця (фото й відео перехоплень)"},
    "assumed": ["cruise_ms", "alt_m", "dive_m", "start_m", "aim_m", "stagger_s",
                "пікірування з тією ж швидкістю (справжнє швидше)", "гучність, радіо й розмір: див. ring_wing_targets"],
    "sources": ["https://www.pravda.com.ua/eng/news/2026/03/27/8027474/",
                "https://www.techradar.com/pro/ukraine-shoots-down-bizarre-russian-ring-drone-after-working-out-it-wasnt-a-ufo",
                "https://www.eurasiantimes.com/russia-revives-u-s-concept-drone/"],
}


def ring_wing_targets(n: int = 4, seed: int = 1, *, size: str = "micro", quiet_db: float = 0.0, fiber: bool = False,
                      speed: float | None = None) -> list[Target]:
    """n заходів на об'єкт у (0, 0) з різних боків, один за одним: прямо на висоті, наприкінці пікірування до землі в точці
    удару. Шлях закінчується ударом, тож «до кінця шляху» тут означає «до удару».
    size: клас помітності для радара (fusion.detection.SIZES); quiet_db: на скільки дБ тихіший за еталонний дрон, на якого
    відкалібровано мікрофон; fiber: керування по оптоволокну, RF-детектор не чує нічого. Шляхи від них не залежать."""
    rng = np.random.default_rng(seed)
    v = RING["cruise_ms"] if speed is None else speed
    out = []
    for k in range(n):
        ang = 2 * np.pi * k / n + rng.uniform(-0.3, 0.3)
        start = RING["start_m"] * np.array([np.cos(ang), np.sin(ang)])
        aim = RING["aim_m"] * np.sqrt(rng.uniform()) * np.array([np.cos(b := rng.uniform(-np.pi, np.pi)), np.sin(b)])
        alt = rng.uniform(*RING["alt_m"])
        dive = aim + (start - aim) / np.linalg.norm(start - aim) * RING["dive_m"]
        t0 = RING["stagger_s"] * k
        t1 = t0 + float(np.linalg.norm(dive - start)) / v
        t2 = t1 + float(np.hypot(RING["dive_m"], alt)) / v
        out.append(Target(f"R{k}", [(t0, *start, alt), (t1, *dive, alt), (t2, *aim, 0.0)], rel=SIZES[size],
                          loud=10 ** (-quiet_db / 10), radio=0.0 if fiber else 1.0))
    return out
