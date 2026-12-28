"""Трекер: EKF + gating за Махаланобісом + Hungarian + життєвий цикл M/N."""
import math
from collections import defaultdict, deque
from collections.abc import Callable, Iterable, Sequence
from typing import Literal

import numpy as np
from scipy.optimize import linear_sum_assignment
from scipy.stats import chi2

from dronewatch.fusion.models import Floats, Sensor, cv_matrices

GATE_P = 0.999
BIG = 1e9
N_WINDOW = 5                 # вікно підтвердження (скани)
CONFIRM_W = 7                # поріг ваги: радар-детекція важить 2, кожен пеленг 1, максимум 3 за скан
MAX_MISSES = 6               # скільки сканів confirmed-трек живе без детекцій (coasting)
Q_MODELS = (1.0, 12.0)       # м/с²: шум прискорення спокійної та маневрової моделей (IMM)
MU0 = (0.8, 0.2)
TRANS = np.array([[0.96, 0.04], [0.10, 0.90]])  # перехід між моделями за скан
MERGE_DIST = 40.0            # м, для видалення дублікатів та ghost-ініціалізацій
ASSUMED_ALT, ALT_SIGMA = 60.0, 100.0
# Розкид горизонтальної швидкості (м/с, 1σ) лише для ДРУГОЇ спроби привʼязки до треку з однією детекцією радара (реактивні
# цілі: 600 км/год це 83 м за пів секунди). Звичайна привʼязка лишається з 15 м/с: ширший старт для всіх гіршив повільні цілі.
FAST_V_STD = 100.0
# Друга спроба діє лише на НАСТУПНОМУ звіті того самого радара і не пізніше за стільки секунд (радар на 1 Гц). Без цих меж
# старі одиночні відмітки склеювались із хибними й сусідніми, і в рої хибних треків ставало вдвічі більше.
FAST_MAX_GAP_S = 1.0
# Радар швидший за скан: відмітки одного скану, що далі за стільки метрів від нового треку, його повтором не вважаються (швидка ціль
# зсувається не більше ніж на ~150 м за скан 0,5 с).
FAST_REPEAT_REACH = 200.0
BIAS_RATE = 0.02            # швидкість навчання онлайн-оцінки bias
# Частка дальності радара, де він ЗОБОВʼЯЗАНИЙ бачити ціль: лише там його мовчання робить трек підозрілим (RADAR_MISS_LIMIT,
# engine.require_radar). Запас 10% навмисний: на краю дальності радар ловить ціль нестабільно, і суворе правило вбивало б
# справжні треки. Це не межа, де радар узагалі дає позицію: її (100% дальності) показує service/coverage.py, і так і має бути.
RADAR_COVER = 0.9
# Скільки секунд двоє поруч вважаються різними цілями після скану, де ОДИН радар дав обом окремі відмітки. Без памʼяті один
# пропуск радара зливав би пару; довша тримала б двійника довше. Для повільного радара: щонайменше два його огляди з запасом.
APART_HOLD_S = 2.0
# с: відмітки одного радара, ближчі за віком, з одного огляду, тож одна ціль двох таких не дає. Дальші можуть бути повтором
# (радар на 10 Гц бачить ту саму ціль кілька разів за скан).
SAME_LOOK_S = 0.03
RADAR_MISS_LIMIT = 6         # сканів без радара в його зоні, і трек (з пеленгів) видаляється
MAX_TRACKS = 150             # стеля на кількість треків: інакше потік хибних детекцій роздуває стан без меж
MAX_BEARING_CANDIDATES = 30  # скільки непривʼязаних пеленгів від одного датчика йде в тріангуляцію за скан (вона O(n^2))


# Спільна привʼязка пеленгів, коли живого радара немає (Tracker._share_bearings)
SHARE_ROUNDS = 30            # стеля ітерацій; у рої збігається за 5-15
SHARE_TOL = 1e-4             # зміна повідомлень, після якої далі рахувати нема чого
SHARE_PD = (0.05, 0.95)      # паспортна Pd у цих межах: з 0 чи 1 відношення Pd/(1-Pd) вироджується
# Хибних пеленгів від датчика за скан не менше за стільки. Живий конфіг цього числа не має (там 0), тож це припущення, як у симуляторі.
# Замір на 3 RF: від 0,3 до 1 результат той самий, із 0,01-0,1 гірший (трек надто вірить, що кожен пеленг чийсь).
SHARE_CLUTTER_MIN = 0.3
SAME_BEARING = 1e-9          # рад: пеленги ближчі за це вважаються повтором одного повідомлення
SHARE_AGE_STEP = 0.1         # с: пеленги, ближчі за віком, мають спільний якобіан (відхил і так рахується за точним віком)


Leftover = tuple[Sensor, Floats, float]   # (датчик, пеленг без треку, вік вимірювання)


def association_shares(ratio: Floats) -> Floats:
    """ratio[i, j]: у скільки разів імовірніше, що пеленг j від треку i, ніж що трек пропущено, а пеленг хибний (0: поза
    воротами). Повертає p[i, j]: ймовірність пари за умови, що пеленг має не більше одного треку, а трек не більше одного
    пеленга. Сума рядка до 1; решта це «цього треку датчик не почув».
    Точна відповідь потребує перебору всіх розкладів, тож рахуємо наближено, обміном повідомленнями (loopy belief
    propagation, Williams, Lau, IEEE TAES 50(4), 2014): ціна O(треки x пеленги) на ітерацію."""
    back = np.ones_like(ratio)    # пеленг -> трек: наскільки пеленг вільний від решти треків
    for _ in range(SHARE_ROUNDS):
        w = ratio * back
        out = ratio / (1.0 + w.sum(axis=1, keepdims=True) - w)
        new = 1.0 / (1.0 + out.sum(axis=0, keepdims=True) - out)
        done = float(np.abs(new - back).max()) < SHARE_TOL
        back = new
        if done:
            break
    w = ratio * back
    return w / (1.0 + w.sum(axis=1, keepdims=True))


def _apart_hold(radar: Sensor) -> float:
    return max(APART_HOLD_S, 2.25 * radar.period)


class Track:
    def __init__(self, x: Floats, P: Floats, t: float, track_id: int) -> None:
        self.id = track_id   # номер видає Tracker._new_track: у кожного трекера свій лічильник
        self.models = [(x.copy(), P.copy()) for _ in Q_MODELS]
        self.mu = np.array(MU0)
        self.x, self.P = x, P
        self._combine()
        self.state: Literal["TENTATIVE", "CONFIRMED"] = "TENTATIVE"
        self.hist: deque[int] = deque(maxlen=N_WINDOW)
        self.misses = 0
        self.born = t
        self.counted_at = t   # час останнього скану, зарахованого в життєвий цикл (для повільних радарів не кожен скан)
        self.confirmed_at: float | None = None   # час підтвердження; None, доки трек TENTATIVE
        self.kinds: defaultdict[str, float] = defaultdict(lambda: -1e9)  # фізичний тип датчика -> час останньої детекції
        self.heard: dict[str, float] = {}   # датчик -> час скану, коли він востаннє влучив у трек
        self.heard_z: dict[str, Floats] = {}   # пеленговий датчик -> сам пеленг того влучання
        self.looks: dict[str, list[tuple[float, float, Floats]]] = {}   # радар -> перші відмітки його останніх сканів: (скан, вік, замір)
        self.updated = False
        # (час скану, час вимірювання, позиція, її коваріація, радар), доки швидкість не виміряна: у треку лише ОДНА детекція
        # радара і той радар ще не звітував знову. Інакше None.
        self.first_hit: tuple[float, float, Floats, Floats, str] | None = None
        self.hit_w = 0
        self.radar_hit = False
        self.radar_scans: deque[int] = deque(maxlen=N_WINDOW)
        self.radar_miss = 0

    def _combine(self) -> None:
        """Моментне злиття моделей у єдиний стан x, P (його бачать gating і решта коду)."""
        self.x = sum((m * x for m, (x, _) in zip(self.mu, self.models, strict=True)), np.zeros_like(self.x))
        self.P = sum((m * (P + np.outer(x - self.x, x - self.x)) for m, (x, P) in zip(self.mu, self.models, strict=True)),
                     np.zeros_like(self.P))

    def predict(self, dt: float) -> None:
        """IMM: змішування моделей за матрицею переходів, потім предикція кожної зі своїм шумом."""
        c = TRANS.T @ self.mu                                  # прогнозовані ваги моделей
        mixed = []
        for j in range(len(Q_MODELS)):
            w = TRANS[:, j] * self.mu / c[j]                   # P(модель i була | зараз j)
            x0 = sum(wi * x for wi, (x, _) in zip(w, self.models, strict=True))
            P0 = sum(wi * (P + np.outer(x - x0, x - x0)) for wi, (x, P) in zip(w, self.models, strict=True))
            F, Q = cv_matrices(dt, Q_MODELS[j])
            mixed.append((F @ x0, F @ P0 @ F.T + Q))
        self.models, self.mu = mixed, c
        self._combine()

    def assume_fast(self, t: float) -> None:
        """Прогноз від першої детекції заново, ніби ціль може бути швидкою (FAST_V_STD по горизонталі, по висоті як на старті)."""
        assert self.first_hit is not None
        _, measured, pos, cov, _ = self.first_hit
        x = np.concatenate([pos, np.zeros(3)])
        P = np.diag([0.0] * 3 + [FAST_V_STD ** 2, FAST_V_STD ** 2, 15 ** 2])
        P[:3, :3] = cov
        F, Q = cv_matrices(t - measured, Q_MODELS[-1])
        x, P = F @ x, F @ P @ F.T + Q
        self.models = [(x.copy(), P.copy()) for _ in Q_MODELS]
        self.mu = np.array(MU0)
        self._combine()

    def update(self, sensor: Sensor, z: Floats, t: float, age: float = 0.0, passes: int = 1) -> None:
        """passes > 1: лінеаризація заново біля вже виправленого стану (ітерований EKF). Потрібно лише там, де прогноз далеко
        від заміру: друга відмітка швидкої цілі, особливо близько до радара, інакше швидкість виходить із перекосом."""
        if sensor.kind == "radar":
            self.first_hit = None
            self.saw(sensor, z, t, age)
        like = np.zeros(len(self.models))
        for j, (x, P) in enumerate(self.models):
            new = x
            for _ in range(passes):
                H = sensor.jacobian(new, age)
                y = sensor.residual(z, sensor.h(new, age)) - H @ (x - new)
                S = H @ P @ H.T + sensor.R
                K = P @ H.T @ np.linalg.inv(S)
                new = x + K @ y
            I_KH = np.eye(6) - K @ H
            self.models[j] = (new, I_KH @ P @ I_KH.T + K @ sensor.R @ K.T)  # форма Джозефа
            like[j] = np.exp(-0.5 * y @ np.linalg.solve(S, y)) / np.sqrt((2 * np.pi) ** sensor.dim * np.linalg.det(S))
        self.mu = self.mu * like + 1e-12
        self.mu /= self.mu.sum()
        self._combine()
        self.mark_hit(sensor, t)

    def update_shared(self, sensor: Sensor, zs: Floats, ages: Floats, shares: Floats, costs: Floats, t: float) -> bool:
        """Оновлення пеленгового датчика зваженою сумою пеленгів (PDA): shares[j] це ймовірність, що zs[j] від цієї цілі, решта
        до 1 означає, що її не почули. Невпевненість, чий пеленг, лишається в P. costs: рядок вартостей (d2 + ln S), з якого
        вийшли частки. False, якщо вийшли не скінченні числа: стан тоді не змінено.
        Частки пораховано за спільним станом. Кожна модель IMM пояснює пеленг краще чи гірше за нього, тож має свої частки
        (shares * fit) і свою вагу (їхня сума разом із пропуском); для одного треку це точна формула Байєса."""
        near = shares > 0
        zs, ages, shares, costs = zs[near], ages[near], shares[near], costs[near]
        missed = max(0.0, 1.0 - float(shares.sum()))
        # гілки за віком: у кожної свій якобіан; зазвичай вік один на всі пеленги датчика
        steps = np.round(ages / SHARE_AGE_STEP)
        groups = [steps == step for step in np.unique(steps)] if ages.min() < ages.max() else [np.ones(len(ages), bool)]
        lags = [float(ages[same].mean()) for same in groups]
        base = shares * np.exp(0.5 * costs)
        models, like = [], np.zeros(len(self.models))
        for i, (x, P) in enumerate(self.models):
            Y = sensor.residuals(zs, sensor.h_ages(x, ages))[:, 0]
            weights, branches = np.zeros(len(zs)), []
            for same, lag in zip(groups, lags, strict=True):
                H = sensor.jacobian(x, lag)[0]
                PH = P @ H
                S = float(H @ PH + sensor.R[0, 0])
                weights[same] = base[same] * np.exp(-0.5 * Y[same] ** 2 / S) / math.sqrt(S)
                branches.append((same, PH / S, S))
            like[i] = missed + float(weights.sum())
            weights /= like[i]
            # сума гілок «не почули» (P) і «почули» (P - K Kt S) плюс розкид їхніх центрів
            shift, cov = np.zeros(6), P
            for same, K, S in branches:
                w, y = weights[same], Y[same]
                shift = shift + K * float(w @ y)
                cov = cov + np.outer(K, K) * float(w @ (y * y - S))
            models.append((x + shift, cov - np.outer(shift, shift)))
        mu = self.mu * like + 1e-12
        mu /= mu.sum()
        if not (np.isfinite(mu).all() and all(np.isfinite(x).all() and np.isfinite(P).all() for x, P in models)):
            return False
        self.models, self.mu = models, mu
        self._combine()
        self.mark_hit(sensor, t)
        return True

    def saw(self, radar: Sensor, z: Floats, t: float, age: float) -> None:
        """Перша відмітка радара за скан (повтори швидкого радара її не заміняють). Памʼятаємо їх, доки діє доказ (_apart_hold):
        пара могла мати окремі відмітки ще ДО того, як зблизилась до межі злиття."""
        past = self.looks.get(radar.name, [])
        if not past or past[-1][0] != t:
            self.looks[radar.name] = [look for look in past if t - look[0] <= _apart_hold(radar)] + [(t, age, z)]

    def seen_apart(self, radar: str, z: Floats, t: float, age: float) -> bool:
        """Чи дав цей радар у тому самому огляді цьому треку ІНШУ відмітку, ніж z: тоді z від другої цілі поруч. Та сама
        відмітка двічі (повторна доставка) нічого не доводить."""
        return any(at == t and abs(was - age) <= SAME_LOOK_S and not np.array_equal(mine, z) for at, was, mine in self.looks.get(radar, ()))

    def mark_hit(self, sensor: Sensor, t: float) -> None:
        """Облік детекції для життєвого циклу треку; стан фільтра не змінює."""
        self.updated = True
        self.hit_w += 2 if sensor.kind == "radar" else 1
        self.radar_hit |= sensor.kind == "radar"
        self.kinds[sensor.label] = t
        self.heard[sensor.name] = t

    def score(self, t: float, window: float = 3.0) -> float:
        """Достовірність: різні за фізикою датчики цінніші за однакові; історія додає довіри."""
        n_kinds = sum(1 for ts in self.kinds.values() if t - ts <= window)
        return n_kinds + 0.05 * sum(self.hist)

    def gate_costs(self, sensor: Sensor, zs: Floats, ages: Floats | None = None) -> tuple[Floats, Floats]:
        """Відстань Махаланобіса d2 і вартість (d2 + ln det S) від треку до КОЖНОГО вимірювання з zs (m, dim).
        Прогноз h(x), якобіан, S, S^-1 і ln det S залежать лише від пари «трек × датчик», тож рахуємо їх один раз,
        а не для кожного вимірювання, і весь рядок вартостей отримуємо однією матричною операцією.
        ages: вік кожного вимірювання; прогноз тоді свій на кожне, а S одна на всіх (за середнім віком, за скан майже стала)."""
        if ages is None or not ages.any():
            H = sensor.jacobian(self.x)
            Y = sensor.residuals(zs, sensor.h(self.x))
        else:
            H = sensor.jacobian(self.x, float(ages.mean()))
            Y = sensor.residuals(zs, sensor.h_ages(self.x, ages))
        S = H @ self.P @ H.T + sensor.R
        d2 = np.einsum("ij,jk,ik->i", Y, np.linalg.inv(S), Y)
        return d2, d2 + np.linalg.slogdet(S)[1]


class Tracker:
    def __init__(self, sensors: Iterable[Sensor], online_bias: bool = False, max_tracks: int = MAX_TRACKS, first_id: int = 1,
                 ground: Callable[[float, float], float] | None = None) -> None:
        """first_id: з якого номера почати треки. Рушій після скидання передає сюди next_id старого трекера, щоб номери
        не повторювались: тривоги й журнал посилаються на номер цілі."""
        self.next_id = first_id
        self.ground = ground   # висота землі в системі трекера (NaN: невідома); None: земля пласка, на нулі
        self.online_bias = online_bias
        self.max_tracks = max_tracks
        self.dropped = {"tracks_capped": 0, "bearings_truncated": 0}  # що відкинуто через стелі в останньому скані
        self.sensors = {s.name: s for s in sensors}
        self.tracks: list[Track] = []
        self.t: float | None = None
        self.radars = [s for s in sensors if s.kind == "radar"]
        self.down: set[str] = set()    # імена датчиків, визнаних відмовленими (виставляє сервіс за станом здоровʼя)
        self.heard: set[str] | None = None    # імена датчиків, що озивалися в цьому скані; None = усі (поведінка прототипу)
        self.last_heard: dict[str, float] = {}   # коли датчик озивався востаннє (радар із period мовчить між оглядами)

    def _new_track(self, x: Floats, P: Floats, t: float) -> Track:
        tr = Track(x, P, t, self.next_id)
        self.next_id += 1
        return tr

    def _init_from_radar(self, s: Sensor, z: Floats, t: float, age: float = 0.0) -> Track:
        """Позиція рівно з заміру, її похибка з похибки самого радара: R (дальність, азимут, елевація), перенесена в x, y, z
        якобіаном J. Далеко кутова похибка дає десятки й сотні метрів, зблизька точним радаром лише метри. Замір уже
        використано тут, тому вдруге фільтр ним не оновлюється: це подвоїло б довіру до одного відліку."""
        r, az, el = z
        ca, sa, ce, se = np.cos(az), np.sin(az), np.cos(el), np.sin(el)
        pos = s.pos + r * np.array([ce * ca, ce * sa, se])
        J = np.array([[ce * ca, -r * ce * sa, -r * se * ca],
                      [ce * sa, r * ce * ca, -r * se * sa],
                      [se, 0.0, r * ce]])
        P = np.diag([0.0] * 3 + [15 ** 2] * 3)
        P[:3, :3] = J @ s.R @ J.T
        cov = P[:3, :3].copy()
        if age:   # заміряно раніше за скан, швидкість невідома: позиція та сама, а невизначеність на час скану більша
            F, _ = cv_matrices(age, 0.0)
            P = F @ P @ F.T
        tr = self._new_track(np.concatenate([pos, np.zeros(3)]), P, t)
        tr.first_hit = (t, t - age, pos, cov, s.name)
        return tr

    def _init_from_bearings(self, s1: Sensor, z1: Floats, s2: Sensor, z2: Floats, t: float) -> Track | None:
        """Перетин двох променів у горизонтальній площині (тріангуляція)."""
        d1 = np.array([np.cos(z1[0]), np.sin(z1[0])])
        d2 = np.array([np.cos(z2[0]), np.sin(z2[0])])
        A = np.array([d1, -d2]).T
        if abs(np.linalg.det(A)) < 0.15:  # майже паралельні промені: геометрія погана
            return None
        k = np.linalg.solve(A, s2.pos[:2] - s1.pos[:2])
        # Далі межа одна: дальність самого датчика. Менша стала шкодить: пеленги далекої цілі, не маючи свого треку, сходяться
        # в хибні цілі ближче (замір на RF 6 км: удвічі більше хибних тривог).
        if k[0] < 0 or k[1] < 0 or k[0] > s1.max_range or k[1] > s2.max_range:
            return None
        xy = s1.pos[:2] + k[0] * d1
        P = np.diag([60 ** 2, 60 ** 2, ALT_SIGMA ** 2] + [15 ** 2] * 3)
        ground = 0.0 if self.ground is None else self.ground(float(xy[0]), float(xy[1]))
        alt = ASSUMED_ALT + (ground if np.isfinite(ground) else 0.0)
        return self._new_track(np.array([xy[0], xy[1], alt, 0, 0, 0], float), P, t)

    def _cover_radars(self, tr: Track) -> list[Sensor]:
        """Справні радари, у зоні покриття яких зараз трек. Відмовлений радар (self.down) цілі «не бачить» нормально,
        тож його мовчання не доказ, що ціль хибна, і правила «обовʼязкове радарне підтвердження» на нього не діють.
        Вертикальний промінь див. _beam_obliges."""
        return [r for r in self.radars
                if r.name not in self.down and np.linalg.norm(tr.x[:3] - r.pos) < RADAR_COVER * r.max_range and r.in_fov(tr.x)
                and self._beam_obliges(r, tr)]

    @staticmethod
    def _beam_obliges(r: Sensor, tr: Track) -> bool:
        """Чи мусить радар бачити трек з огляду на свій вертикальний промінь (над вузьким променем біля радара «конус» без огляду).
        Висоту треку колись міряв радар: зобовʼязаний, лише коли ціль напевно в промені (на краю він ловить її нестабільно, а
        поза ним не бачить зовсім, і мовчання там не доказ, що цілі немає). Висоту знаємо лише з пеленгів (припущення,
        сотня метрів невизначеності): зобовʼязаний, хіба що ціль напевно поза променем. Так хибний перетин пеленгів біля
        радара й далі гине (fail-closed, як і для затулення будинками), а справжня ціль над радаром ні."""
        if r.vfov >= np.pi - 1e-9:   # промінь не обмежений: як і раніше, зобовʼязаний
            return True
        if tr.kinds["radar"] > -1e8:
            return r.surely_inside_vfov(tr.x, tr.P)
        return not r.surely_outside_vfov(tr.x, tr.P)

    def in_radar_cover(self, tr: Track) -> bool:
        # Свідомо без будинків і рельєфу: якщо радар не бачить ціль через затулення,
        # підтвердження радара все одно вимагаємо (fail-closed, рішення користувача).
        return bool(self._cover_radars(tr))

    def _near_existing(self, pos: Floats) -> bool:
        if not self.tracks:
            return False
        X = np.array([tr.x[:3] for tr in self.tracks])
        return bool((np.linalg.norm(X - pos, axis=1) < MERGE_DIST).any())

    def step(self, t: float, detections: list[tuple[str, Floats]], heard: set[str] | None = None,
             down: Iterable[str] = (), ages: Sequence[float] | None = None,
             *, assignments: dict[int, int] | None = None) -> None:
        """detections: список (sensor_name, z). Викликається раз на скан.
        heard: датчики, від яких у цьому скані було ХОЧ ЩОСЬ (детекції або heartbeat). Скан, у якому радар мовчав
        цілком, не рахується як «радар не побачив ціль»: це відсутність звʼязку, а не відсутність цілі.
        down: датчики, визнані відмовленими; їхні правила покриття вимкнені.
        ages: за скільки секунд до t зроблено кожне з detections (None: усі саме в мить t)."""
        dt = 0.0 if self.t is None else t - self.t
        self.t = t
        self.heard, self.down = heard, set(down)
        for name in heard or ():
            self.last_heard[name] = t
        self.dropped = {"tracks_capped": 0, "bearings_truncated": 0}
        for tr in self.tracks:
            tr.updated = False
            tr.hit_w = 0
            tr.radar_hit = False
            if dt > 0:
                tr.predict(dt)

        # Додатковий вихід для спостереження: індекс у detections -> ID треку.
        indices: defaultdict[str, list[int]] = defaultdict(list)
        by_sensor: defaultdict[str, list[tuple[Floats, float]]] = defaultdict(list)
        for k, (name, z) in enumerate(detections):
            if assignments is not None:
                indices[name].append(k)
            by_sensor[name].append((z - self.sensors[name].bias_est, 0.0 if ages is None else ages[k]))

        leftovers_bearing: list[Leftover] = []
        for name, batch in by_sensor.items():
            s = self.sensors[name]
            zs, zage = [z for z, _ in batch], np.array([a for _, a in batch])
            hits: dict[int, int] | None = {} if assignments is not None and s.kind == "radar" else None
            used = self._associate(s, zs, zage, t, leftovers_bearing, hits)
            # radar: непривʼязані детекції стають кандидатами на нові треки
            if s.kind == "radar":
                used |= self._associate_fast(s, zs, zage, t, used, hits)
                used |= self._associate_repeats(s, zs, zage, t, used, hits)
                self._spawn_from_radar(s, zs, zage, t, used, hits)
                if assignments is not None and hits is not None:
                    assignments.update((indices[name][j], tid) for j, tid in hits.items())

        self._triangulate(leftovers_bearing, t)
        self._lifecycle(t, dt)

    def _associate(self, s: Sensor, zs: list[Floats], ages: Floats, t: float, leftovers_bearing: list[Leftover],
                   matches: dict[int, int] | None = None) -> set[int]:
        used = set()
        # трекам без оновлення в цьому скані; один датчик дає не більше одного оновлення на трек
        tracks = self.tracks
        if tracks:
            thr = chi2.ppf(GATE_P, s.dim)
            cost = np.full((len(tracks), len(zs)), BIG)
            Z = np.array(zs)
            for i, tr in enumerate(tracks):
                d2, c = tr.gate_costs(s, Z, ages)
                inside = d2 <= thr
                cost[i, inside] = c[inside]
            rows, cols = linear_sum_assignment(cost)
            shares = self._share_bearings(s, cost) if s.kind == "bearing" and self._radar_blind() else None
            for i, j in zip(rows, cols, strict=True):
                if cost[i, j] < BIG:
                    self._learn_bias(s, tracks[i], zs[j], float(ages[j]))
                    if shares is None or not tracks[i].update_shared(s, Z, ages, shares[i], cost[i], t):
                        tracks[i].update(s, zs[j], t, float(ages[j]))
                    if s.kind == "bearing":
                        tracks[i].heard_z[s.name] = zs[j]
                    if matches is not None:
                        matches[j] = tracks[i].id
                    used.add(j)
        if s.kind == "bearing":
            leftovers_bearing.extend((s, z, float(ages[j])) for j, z in enumerate(zs) if j not in used)
        return used

    def _radar_blind(self) -> bool:
        """Живого радара немає: у розстановці жодного або всі визнано відмовленими."""
        return all(r.name in self.down for r in self.radars)

    @staticmethod
    def _clutter_density(s: Sensor) -> float:
        """Густина хибних пеленгів датчика за скан, 1/рад: рівномірно по сектору огляду."""
        return max(s.clutter_rate, SHARE_CLUTTER_MIN) / s.fov

    def _share_bearings(self, s: Sensor, cost: Floats) -> Floats | None:
        """Частки пеленгів для треків за матрицею вартостей (d2 + ln det S, BIG поза воротами). Без радара сусідні цілі
        стоять майже на одному пеленгу, і жорсткий вибір «один пеленг, один трек» веде трек за чужою ціллю. Тут трек зсувається
        до всіх можливих пеленгів потроху. Хто влучив і які пеленги вільні для нових треків, далі вирішує жорсткий вибір.
        None, якщо числа не скінченні: тоді діє звичайне оновлення."""
        pd = min(max(s.pd, SHARE_PD[0]), SHARE_PD[1])
        scale = pd / (1.0 - pd) / self._clutter_density(s) / math.sqrt(2 * math.pi)
        shares = association_shares(np.where(cost < BIG, scale * np.exp(-0.5 * np.minimum(cost, BIG)), 0.0))
        return shares if np.isfinite(shares).all() else None

    def _attach_rounds(self, s: Sensor, zs: list[Floats], ages: Floats, t: float, free: list[int],
                       tracks: list[Track], matches: dict[int, int] | None = None) -> set[int]:
        """Віддає вільні відмітки (індекси free) трекам `tracks` раундами: за раунд не більше одного оновлення на трек і однієї
        відмітки на оновлення, раундів стільки, скільки відміток на ціль. Кожна відмітка йде зі своїм віком, а прогноз
        фільтра відкочується на цей вік, тож порядок відміток не важить. Повертає індекси привʼязаних."""
        taken: set[int] = set()
        thr = chi2.ppf(GATE_P, s.dim)
        while free and tracks:
            Z, A = np.array([zs[j] for j in free]), ages[free]
            cost = np.full((len(tracks), len(free)), BIG)
            for i, tr in enumerate(tracks):
                d2, c = tr.gate_costs(s, Z, A)
                cost[i, d2 <= thr] = c[d2 <= thr]
            hits = [(i, j) for i, j in zip(*linear_sum_assignment(cost), strict=True) if cost[i, j] < BIG]
            if not hits:
                break
            for i, j in hits:
                tracks[i].update(s, zs[free[j]], t, float(A[j]))
                if matches is not None:
                    matches[free[j]] = tracks[i].id
                taken.add(free[j])
            free = [k for k in free if k not in taken]
        return taken

    def _associate_repeats(self, s: Sensor, zs: list[Floats], ages: Floats, t: float, used: set[int],
                            matches: dict[int, int] | None = None) -> set[int]:
        """Радар швидший за скан дає за скан кілька відміток однієї цілі (10 Гц при scan_dt 0,5 с: пʼять). Перший прохід бере
        одну на трек, решта лишалась вільною й ставала новими треками. Тут вони йдуть тим самим трекам ще раз."""
        # лише трекам, яких у цьому скані вже оновив радар: повтор відмітки належить цілі, яку він щойно бачив. Усім трекам було б
        # дорого в потопі хибних відміток (кожен раунд рахує ворота всіх треків проти всіх вільних відміток)
        seen = [tr for tr in self.tracks if tr.updated and tr.radar_hit]
        return self._attach_rounds(s, zs, ages, t, [j for j in range(len(zs)) if j not in used], seen, matches)

    def _spawn_from_radar(self, s: Sensor, zs: list[Floats], ages: Floats, t: float, used: set[int],
                           matches: dict[int, int] | None = None) -> None:
        """Вільні відмітки радара стають новими треками, від найстарішої. Решта відміток того ж скану, що лежать близько до
        нового треку (за час між відмітками швидка ціль зсувається на десятки метрів), йдуть йому як друга відмітка за
        припущенням швидкої цілі, а не стають двійниками."""
        free = sorted((j for j in range(len(zs)) if j not in used), key=lambda j: -float(ages[j]))
        if not free:
            return
        # положення відміток у просторі: відсів «близько до нового треку» без воріт, бо в потопі хибних відміток їх сотні
        R = np.array([zs[j] for j in free])
        ce, se = np.cos(R[:, 2]), np.sin(R[:, 2])
        where = s.pos + R[:, :1] * np.column_stack([ce * np.cos(R[:, 1]), ce * np.sin(R[:, 1]), se])
        place = dict(zip(free, where, strict=True))
        while free:
            j = free.pop(0)
            if len(self.tracks) >= self.max_tracks:
                self.dropped["tracks_capped"] += 1
                continue
            tr = self._init_from_radar(s, zs[j], t, float(ages[j]))
            near_tracks = [m for m in self.tracks if np.linalg.norm(m.x[:3] - tr.x[:3]) < MERGE_DIST]
            if not all(m.seen_apart(s.name, zs[j], t, float(ages[j])) for m in near_tracks):
                continue   # двійник чи привид; окрема ціль лише та, поруч з якою КОЖЕН трек має в цьому огляді свою відмітку
            tr.mark_hit(s, t)
            tr.saw(s, zs[j], t, float(ages[j]))
            self.tracks.append(tr)
            if matches is not None:
                matches[j] = tr.id
            near = [k for k in free if np.linalg.norm(place[k] - tr.x[:3]) <= FAST_REPEAT_REACH]
            if near:   # друга відмітка швидкої цілі, далі в треку вже є швидкість і решта йде звичайним проходом
                paired = {near[n] for n in self._pair_fast(s, [zs[k] for k in near], ages[near], [tr], t, near, matches)}
                if paired:
                    free = [k for k in free if k not in paired]
                    rest = [k for k in near if k not in paired]
                    free = [k for k in free if k not in self._attach_rounds(s, zs, ages, t, rest, [tr], matches)]

    def _associate_fast(self, s: Sensor, zs: list[Floats], ages: Floats, t: float, used: set[int],
                         matches: dict[int, int] | None = None) -> set[int]:
        """Друга спроба для детекцій радара, які не взяв жоден трек: чи це не швидка ціль із треку, що має лише одну детекцію
        радара (швидкість ще невідома). Треки з виміряною швидкістю сюди не потрапляють. Повертає індекси привʼязаних.
        Цей звіт радара s був останнім шансом для його власних давніших одиночних відміток."""
        free = [j for j in range(len(zs)) if j not in used]
        gap = max(FAST_MAX_GAP_S, 1.25 * s.period)
        young = [tr for tr in self.tracks
                 if not tr.updated and tr.first_hit is not None and 0 < t - tr.first_hit[0] <= gap + 1e-6]
        used_here = self._pair_fast(s, [zs[j] for j in free], ages[free], young, t, free, matches) if free and young else set()
        for tr in self.tracks:
            if tr.first_hit is not None and tr.first_hit[4] == s.name and tr.first_hit[0] < t:
                tr.first_hit = None
        return {free[j] for j in used_here}

    def _pair_fast(self, s: Sensor, zs: list[Floats], ages: Floats, young: list[Track], t: float,
                   indices: list[int], matches: dict[int, int] | None) -> set[int]:
        """Привʼязка zs до молодих треків із припущенням швидкої цілі. Повертає індекси в zs."""
        thr = chi2.ppf(GATE_P, s.dim)
        Z = np.array(zs)
        cost = np.full((len(young), len(zs)), BIG)
        saved = [(tr.models, tr.mu) for tr in young]
        for i, tr in enumerate(young):
            tr.assume_fast(t)
            d2, c = tr.gate_costs(s, Z, ages)
            cost[i, d2 <= thr] = c[d2 <= thr]
        taken: dict[int, int] = {i: j for i, j in zip(*linear_sum_assignment(cost), strict=True) if cost[i, j] < BIG}
        for i, tr in enumerate(young):
            if i in taken:
                tr.update(s, zs[taken[i]], t, float(ages[taken[i]]), passes=3)
                if matches is not None:
                    matches[indices[taken[i]]] = tr.id
            else:   # нічого не знайшлося: повертаємо звичайний прогноз
                tr.models, tr.mu = saved[i]
                tr._combine()
        return {int(j) for j in taken.values()}

    def _learn_bias(self, s: Sensor, tr: Track, z: Floats, age: float = 0.0) -> None:
        """Відносний bias пеленгових датчиків: їхні нев'язки відносно підтвердженого треку, який щойно тримав радар.
        Абсолютний bias самого радара так не оцінити (треки тримаються за ним), для цього потрібен еталон."""
        if not self.online_bias or s.kind == "radar" or tr.state != "CONFIRMED" or sum(list(tr.radar_scans)[-2:]) == 0:
            return
        y = s.residual(z, s.h(tr.x, age))
        s.bias_est = s.bias_est + BIAS_RATE * np.clip(y, -3 * s.sigma, 3 * s.sigma)

    def _triangulate(self, leftovers: list[Leftover], t: float) -> None:
        per_sensor: defaultdict[str, int] = defaultdict(int)
        kept: list[Leftover] = []
        for s, z, age in leftovers:  # стеля кандидатів: за нормальної роботи їх одиниці, тож це лише захист від потопу
            if per_sensor[s.name] < MAX_BEARING_CANDIDATES:
                per_sensor[s.name] += 1
                kept.append((s, z, age))
            else:
                self.dropped["bearings_truncated"] += 1
        leftovers = kept
        for a in range(len(leftovers)):
            for b in range(a + 1, len(leftovers)):
                (s1, z1, age1), (s2, z2, age2) = leftovers[a], leftovers[b]
                if s1.name == s2.name:
                    continue
                if len(self.tracks) >= self.max_tracks:
                    self.dropped["tracks_capped"] += 1
                    return
                tr = self._init_from_bearings(s1, z1, s2, z2, t)
                if tr is None or self._near_existing(tr.x[:3]):
                    continue
                tr.update(s1, z1, t, age1)
                tr.update(s2, z2, t, age2)
                self.tracks.append(tr)

    def _waiting(self, tr: Track, t: float, dt: float) -> bool:
        """Чи цей скан для треку «порожній за розкладом»: усі радари, що можуть його бачити, повільні (period > 0), і жоден ще
        не мав нового огляду. Такий скан не пропуск: не рахується ні в підтвердженні, ні в misses. Чверть періоду запасу, щоб
        огляд, який запізнився на скан, не став пропуском; далі справжні пропуски рахуються по одному на period."""
        periods = [r.period for r in self.radars
                   if r.name not in self.down and np.linalg.norm(tr.x[:3] - r.pos) <= r.max_range and r.in_fov(tr.x)
                   and self._beam_obliges(r, tr)]
        period = min(periods, default=0.0)
        if tr.updated or period <= dt:
            tr.counted_at = t
            return False
        if t - tr.counted_at < 1.25 * period - 1e-6:
            return True
        tr.counted_at += period
        return False

    def _radar_on_air(self, r: Sensor, t: float) -> bool:
        """Радар на звʼязку: озивався в цьому скані, а повільний (period) за останні півтора періоду."""
        if self.heard is None or r.name in self.heard:
            return True
        return r.period > 0 and t - self.last_heard.get(r.name, -math.inf) <= 1.5 * r.period

    @staticmethod
    def _look_overdue(r: Sensor, tr: Track, t: float) -> bool:
        """Чи мав радар r уже побачити цей трек знову. Між оглядами повільного радара (period) тиша нічого не доводить, хоч
        пеленги й оновлюють трек щоскану (тому _waiting тут не допомагає), і лічильник пропусків доходив до межі ще до огляду.
        Лічильник росте як завжди, тож для радара до 2,4 с це нічого не змінює: довша поблажка додавала хибних тривог.
        Трек, якого радар не бачив ніколи, поблажки не має:
        це може бути хибний перетин пеленгів, і він гине так само швидко, як за радара на кожен скан."""
        return t - tr.kinds["radar"] > 1.25 * r.period + 1e-6 or r.period <= 0

    def _lifecycle(self, t: float, dt: float) -> None:
        alive = []
        for tr in self.tracks:
            if self._waiting(tr, t, dt):
                alive.append(tr)
                continue
            tr.hist.append(min(3, tr.hit_w))
            tr.radar_scans.append(1 if tr.radar_hit else 0)
            cover_radars = self._cover_radars(tr)
            cover = bool(cover_radars)
            if tr.radar_hit or not cover:
                tr.radar_miss = 0
            elif any(self._radar_on_air(r, t) for r in cover_radars):
                tr.radar_miss += 1  # радар на звʼязку й цілі не бачить
            # інакше радар цілком мовчав у цьому скані: лічильник заморожено, трек не вбиваємо
            # судить лише радар на звʼязку: без нього прострочений огляд нічого не каже про ціль
            if tr.radar_miss >= RADAR_MISS_LIMIT and any(self._radar_on_air(r, t) and self._look_overdue(r, tr, t) for r in cover_radars):
                continue  # у зоні радара, а той цілі не бачить: це ghost
            tr.misses = 0 if tr.updated else tr.misses + 1
            if tr.state == "TENTATIVE":
                if sum(tr.hist) >= CONFIRM_W and (not cover or sum(tr.radar_scans) >= 1):
                    tr.state, tr.confirmed_at = "CONFIRMED", t
                elif len(tr.hist) == N_WINDOW:
                    continue  # не підтвердився: видаляємо
            elif tr.misses >= MAX_MISSES:
                continue
            alive.append(tr)
        # злиття дублікатів: лишаємо старіший трек
        alive.sort(key=lambda x: x.born)
        merged: list[Track] = []
        blind = self._radar_blind()
        for tr in alive:
            if any(np.linalg.norm(tr.x[:3] - m.x[:3]) < MERGE_DIST / 2 and tr.state == m.state
                   and not self._radar_apart(tr, m, t) and not (blind and self._heard_apart(tr, m, t)) for m in merged):
                continue
            merged.append(tr)
        self.tracks = merged

    def _radar_apart(self, a: Track, b: Track, t: float) -> bool:
        """Чи довів один радар щойно (APART_HOLD_S), що це дві цілі: дав обом різні відмітки в одному огляді. Відмітки різних
        радарів не доказ: кожен помиляється по-своєму, а ціль одна."""
        return any(t - at <= _apart_hold(self.sensors[name]) and b.seen_apart(name, z, at, age)
                   for name, looks in a.looks.items() for at, age, z in looks)

    def _heard_apart(self, a: Track, b: Track, t: float) -> bool:
        """Чи дав один пеленговий датчик у цьому скані обом підтвердженим трекам РІЗНІ пеленги. Датчик дає на ціль один пеленг за
        скан, тож це дві цілі поруч, а не дублікат. Той самий пеленг двічі (повторна доставка) нічого не доводить. Потрібно без
        радара: спільні пеленги зближують треки."""
        if not a.state == b.state == "CONFIRMED":
            return False
        return any(a.heard.get(name) == t == b.heard.get(name)
                   and abs(float(self.sensors[name].residual(z, b.heard_z[name])[0])) > SAME_BEARING
                   for name, z in a.heard_z.items() if name in b.heard_z)

    def confirmed(self) -> list[Track]:
        return [tr for tr in self.tracks if tr.state == "CONFIRMED"]
