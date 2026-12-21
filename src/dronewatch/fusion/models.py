"""Моделі датчиків і руху. Усі координати в локальній ENU (метри)."""
import math
from typing import Any, Literal, overload

import numpy as np
from numpy.typing import ArrayLike, NDArray

from dronewatch.fusion import detection

Floats = NDArray[np.float64]
SOUND_SPEED = 343.0   # м/с, сухе повітря при 20 °C; від -10 до +35 °C це 325-352, тобто ±5 %
_HORIZONTAL = np.array([1.0, 1.0, 0.0])
Kind = Literal["radar", "bearing"]   # radar: дальність, азимут, елевація; bearing: лише азимут (RF, акустика)


@overload
def wrap(a: float) -> float: ...
@overload
def wrap(a: Floats) -> Floats: ...
def wrap(a):
    """Кут у діапазон (-pi, pi]; працює і для числа, і для масиву."""
    return (a + np.pi) % (2 * np.pi) - np.pi


class Sensor:
    """kind='radar' міряє (дальність, азимут, елевацію); kind='bearing' лише азимут (RF, акустика)."""

    def __init__(self, name: str, kind: Kind, pos: ArrayLike, sigma: ArrayLike, pd: float, max_range: float, clutter_rate: float,
                 label: str) -> None:
        self.name = name
        self.kind = kind
        self.label = label  # фізичний тип: radar / rf / acoustic
        self.type_id = label  # модель з палітри (sim.SENSOR_TYPES), напр. radar-short; за замовчуванням збігається з label
        self.pos = np.asarray(pos, float)
        self.sigma = np.asarray(sigma, float)
        self.pd = pd
        self.max_range = max_range
        self.heading = np.pi / 2    # куди дивиться датчик, рад, у системі азимута (схід = 0, проти годинникової); за замовчуванням північ
        self.fov = 2 * np.pi        # ширина сектора огляду по азимуту, рад; 2π = круговий огляд
        # Вертикальний промінь: ширина по куту місця й нахил його осі (рад, 0 = горизонт, додатне вгору). π = без обмеження.
        # Ціль вище чи нижче променя датчик не бачить: над вузьким променем радара біля нього «конус», де дрона не видно.
        self.vfov = np.pi
        self.tilt = 0.0
        self.clutter_rate = clutter_rate  # середня кількість хибних детекцій за скан
        self.R = np.diag(self.sigma ** 2)
        self.dim = 3 if kind == "radar" else 1
        self.bias_est = np.zeros(self.dim)  # те, що трекер ВВАЖАЄ зсувом датчика (віднімається від вимірювань)
        self.latency_comp = 0.0             # затримка, яку трекер знає і компенсує, с
        self.bias = np.zeros(self.dim)      # справжня систематична похибка (знає лише симулятор), на відміну від bias_est
        self.latency = 0.0                  # справжня затримка датчика (знає лише симулятор), на відміну від latency_comp
        # Звук іде повільно: акустичний датчик чує дрона там, де той був r/343 секунди тому (на 700 м це 2 с). prop_speed це фізика
        # (її знає лише симулятор), prop_comp те, що враховує трекер; 0 = сигнал миттєвий (радар, RF).
        self.prop_speed = SOUND_SPEED if label == "acoustic" else 0.0
        self.prop_comp = self.prop_speed
        self.period = 0.0                   # раз на скільки секунд датчик оглядає простір; 0 = щоскану (див. Tracker._waiting)

    def in_fov(self, p: ArrayLike) -> bool:
        """Чи потрапляє точка (за горизонтальним напрямком) у сектор огляду датчика. Дальність тут не перевіряється."""
        if self.fov >= 2 * np.pi - 1e-9:
            return True
        d = np.asarray(p, float)[:2] - self.pos[:2]
        return bool(abs(wrap(float(np.arctan2(d[1], d[0])) - self.heading)) <= self.fov / 2)

    @property
    def exponent(self) -> int:
        """Як швидко падає сигнал із відстанню: радар R⁴ (туди й назад), RF і звук R² (випромінює сам дрон)."""
        return 4 if self.kind == "radar" else 2

    def size_rel(self, rel: float, emit: float = 1.0) -> float:
        """Розмір дрона впливає лише на радар (ЕПР); RF і звук чують те, що дрон випромінює: emit, потужність його звуку чи
        радіо відносно еталонного дрона (1 = як еталон, 0,1 = на 10 дБ тихіше, 0 = не випромінює зовсім)."""
        return rel if self.kind == "radar" else emit

    def snr_at(self, r: float, rel: float = 1.0, emit: float = 1.0) -> float:
        return float(detection.snr(self.pd, self.max_range, self.exponent, r, self.size_rel(rel, emit)))

    def pd_at(self, r: ArrayLike, rel: float = 1.0, emit: float = 1.0) -> Any:
        """Ймовірність виявлення за скан на відстані r (м) дрона з відносною помітністю rel і випромінюванням emit (fusion.detection)."""
        out = detection.pd(self.pd, self.max_range, self.exponent, r, self.size_rel(rel, emit))
        return float(out) if np.ndim(out) == 0 else out

    def sigma_at(self, r: float, rel: float = 1.0, emit: float = 1.0) -> Floats:
        """Похибка вимірювання на відстані r: як у даташиті, а при слабшому за еталон сигналі більша."""
        return self.sigma * float(detection.noise_scale(self.pd, self.max_range, self.exponent, r, self.size_rel(rel, emit)))

    def elevation_limits(self) -> tuple[float, float]:
        """Нижній і верхній край променя по куту місця, рад, у межах [-π/2, π/2]."""
        return max(self.tilt - self.vfov / 2, -np.pi / 2), min(self.tilt + self.vfov / 2, np.pi / 2)

    def in_vfov(self, p: ArrayLike) -> bool:
        """Чи потрапляє точка (x, y, z) у вертикальний промінь. Точка без висоти (x, y) вважається в промені: судити нема з чого."""
        q = np.asarray(p, float)
        if self.vfov >= np.pi - 1e-9 or len(q) < 3:
            return True
        d = q[:3] - self.pos[:3]
        el = math.atan2(float(d[2]), math.hypot(float(d[0]), float(d[1])))
        lo, hi = self.elevation_limits()
        return lo - 1e-12 <= el <= hi + 1e-12

    def in_beam(self, p: ArrayLike) -> bool:
        """І сектор по азимуту, і промінь по куту місця. Дальність тут не перевіряється."""
        return self.in_fov(p) and self.in_vfov(p)

    def _elevation_span(self, x: Floats, P: Floats, k: float) -> tuple[float, float]:
        """Найменший і найбільший кут місця цілі на краях її невизначеності: k сигм по висоті й по горизонтальній відстані."""
        d = x[:3] - self.pos[:3]
        rho = math.hypot(float(d[0]), float(d[1]))
        sz = math.sqrt(max(float(P[2, 2]), 0.0))
        sr = math.sqrt(max(float(np.linalg.eigvalsh(P[:2, :2]).max()), 0.0))
        els = [math.atan2(float(d[2]) + a * k * sz, max(rho + b * k * sr, 0.1)) for a in (-1, 1) for b in (-1, 1)]
        return min(els), max(els)

    def surely_outside_vfov(self, x: Floats, P: Floats, k: float = 2.0) -> bool:
        """Ціль поза вертикальним променем навіть на краях своєї невизначеності."""
        if self.vfov >= np.pi - 1e-9:
            return False
        lo, hi = self.elevation_limits()
        e0, e1 = self._elevation_span(x, P, k)
        return e0 > hi or e1 < lo

    def surely_inside_vfov(self, x: Floats, P: Floats, k: float = 2.0) -> bool:
        """Ціль у вертикальному промені навіть на краях своєї невизначеності."""
        if self.vfov >= np.pi - 1e-9:
            return True
        lo, hi = self.elevation_limits()
        e0, e1 = self._elevation_span(x, P, k)
        return e0 >= lo and e1 <= hi

    def travel_time(self, d0: Floats, v: Floats) -> Floats:
        """Скільки йшов сигнал, що дійшов, коли ціль, летячи зі швидкістю v, була в зсуві d0 від датчика; d0: (3,) або (m, 3).
        Випромінив її в точці d0 - τv, тож |d0 - τv| = cτ: квадратне рівняння (c² - v²)τ² + 2(d0·v)τ - |d0|² = 0.
        Лише по горизонталі: пеленг висоти не міряє, а якби τ залежало від неї, фільтр «вивчав» би висоту з шуму азимута (заміряно:
        вона пливла на кілометри). Похибка від цього мала: за 300 м і висоти 60 м це 0,02 с."""
        d0 = np.asarray(d0, float) * _HORIZONTAL
        if not self.prop_comp:
            return np.zeros(d0.shape[:-1])
        v = v * _HORIZONTAL
        b = d0 @ v
        a = max(self.prop_comp ** 2 - float(v @ v), 1.0)   # ціль швидша за звук тут не буває; захист від ділення на нуль
        return (-b + np.sqrt(b * b + a * (d0 * d0).sum(axis=-1))) / a

    def _emitted(self, x: Floats, age: float) -> tuple[Floats, float]:
        """(зсув цілі від датчика в момент випромінювання сигналу, повне відставання від стану x у секундах)."""
        lag = self.latency_comp + age
        d = x[:3] - lag * x[3:6] - self.pos   # де ціль була в момент вимірювання
        if self.prop_comp:
            tau = float(self.travel_time(d, x[3:6]))
            d, lag = d - tau * x[3:6], lag + tau
        return d, lag

    def h(self, x: Floats, age: float = 0.0) -> Floats:
        """age: за скільки секунд до стану x зроблено вимірювання (понад відому затримку latency_comp)."""
        d, _ = self._emitted(x, age)
        az = np.arctan2(d[1], d[0])
        if self.kind == "radar":
            return np.array([np.linalg.norm(d), az, np.arctan2(d[2], np.hypot(d[0], d[1]))])
        return np.array([az])

    def h_ages(self, x: Floats, ages: Floats) -> Floats:
        """h для кількох вимірювань різного віку одного стану: (m, dim), без python-циклу."""
        d = x[:3] - np.outer(self.latency_comp + ages, x[3:6]) - self.pos
        if self.prop_comp:
            d = d - np.outer(self.travel_time(d, x[3:6]), x[3:6])
        az = np.arctan2(d[:, 1], d[:, 0])
        if self.kind == "radar":
            return np.stack([np.linalg.norm(d, axis=1), az, np.arctan2(d[:, 2], np.hypot(d[:, 0], d[:, 1]))], axis=1)
        return az[:, None]

    def residual(self, z: Floats, zp: Floats) -> Floats:
        y = z - zp
        y[1 if self.kind == "radar" else 0] = wrap(y[1 if self.kind == "radar" else 0])
        return y

    def residuals(self, zs: Floats, zp: Floats) -> Floats:
        """residual для пачки вимірювань (m, dim) проти прогнозу zp (одного на всі або свого на кожне), без python-циклу."""
        Y = zs - zp
        k = 1 if self.kind == "radar" else 0
        Y[:, k] = wrap(Y[:, k])
        return Y

    def jacobian(self, x: Floats, age: float = 0.0) -> Floats:
        """Аналітичний якобіан h за станом (дальність, азимут, елевація за позицією й швидкістю).

        Зі зсуву d = p - L*v - s (L = latency_comp): ∂d/∂p = I, ∂d/∂v = -L*I, тож H = [J, -L*J], де J = ∂h/∂d.
        ρ² = dx²+dy², r² = ρ²+dz²:  ∂r/∂d = d/r;  ∂az/∂d = (-dy, dx, 0)/ρ²;  ∂el/∂d = (-dz*dx/ρ, -dz*dy/ρ, ρ)/r².
        Замінює числовий (13 викликів h на виклик), що давав ~70% часу гейтингу. Звіряється з jacobian_numeric у test_models.py."""
        d, lag = self._emitted(x, age)
        rho2 = max(d[0] * d[0] + d[1] * d[1], 1e-9)   # ціль точно над датчиком: азимут вироджений, не ділимо на нуль
        daz = np.array([-d[1] / rho2, d[0] / rho2, 0.0])
        if self.kind == "radar":
            rho = math.sqrt(rho2)
            r2 = rho2 + d[2] * d[2]
            r = math.sqrt(r2)
            J = np.array([d / r, daz, [-d[2] * d[0] / (rho * r2), -d[2] * d[1] / (rho * r2), rho / r2]])
        else:
            J = daz[None, :]
        if self.prop_comp:
            # τ залежить від стану: з |d|² = c²τ² маємо ∂τ/∂p = g = d/(c²τ + d·v), тож ∂d/∂p = I - v gᵀ, ∂d/∂v = -lag (I - v gᵀ)
            v = x[3:6]
            tau = lag - self.latency_comp - age
            dh = d * _HORIZONTAL   # τ рахується по горизонталі (travel_time), тож і похідна лише по ній
            J = J - np.outer(J @ v, dh / max(self.prop_comp ** 2 * tau + float(dh @ v), 1e-9))
        H = np.empty((self.dim, 6))
        H[:, :3] = J
        H[:, 3:] = -lag * J
        return H

    def jacobian_numeric(self, x: Floats, eps: float = 1e-3) -> Floats:
        """Центральні різниці. Лишено лише як еталон для перевірки аналітичного якобіана."""
        H = np.zeros((self.dim, 6))
        for i in range(6):
            dx = np.zeros(6)
            dx[i] = eps
            H[:, i] = self.residual(self.h(x + dx), self.h(x - dx)) / (2 * eps)
        return H


def cv_matrices(dt: float, q: float) -> tuple[Floats, Floats]:
    """Модель постійної швидкості: F і Q (шум прискорення q, м/с²)."""
    F = np.eye(6)
    F[:3, 3:] = dt * np.eye(3)
    Q = np.zeros((6, 6))
    for i in range(3):
        Q[i, i] = dt ** 4 / 4 * q ** 2
        Q[i, i + 3] = Q[i + 3, i] = dt ** 3 / 2 * q ** 2
        Q[i + 3, i + 3] = dt ** 2 * q ** 2
    return F, Q
