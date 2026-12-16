"""Реєстрація датчика за еталонним польотом: спільна оцінка того, де він насправді стоїть, куди «довертає», наскільки
бреше по дальності й куту місця та наскільки зсунутий його годинник.

Еталон це шлях свого дрона з GNSS. Параметри підбираються найменшими квадратами разом, бо поодинці вони маскуються один
під одний (повернутий датчик схожий на зсунутий, запізнілий годинник на повернутий). Чого з даного польоту визначити не
можна, те позначається невизначеним: апріорні межі тримають задачу розвʼязною, а велика апостеріорна σ це чесна відповідь
«не знаю». Позиція дрона вважається точною: систематична похибка GNSS переходить у позицію датчика один до одного."""
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray
from scipy.optimize import least_squares

from dronewatch.fusion.models import Floats

GPS_M = 2.0          # припущення: сталий зсув GNSS по горизонталі за час польоту, 1σ, м (звичайний приймач без RTK)
MIN_USED = 30        # менше вимірювань, що збігаються з еталоном: не калібруємо
# Апріорна σ: наскільки взагалі правдоподібно помилитися при встановленні (припущення)
PRIOR = {"east_m": 10.0, "north_m": 10.0, "range_bias_m": 20.0, "azimuth_bias_deg": 10.0, "elevation_bias_deg": 3.0, "clock_s": 1.0}
# Параметр вважається визначеним, якщо його апостеріорна σ не більша за це
NEEDED = {"east_m": 3.0, "north_m": 3.0, "range_bias_m": 3.0, "azimuth_bias_deg": 0.5, "elevation_bias_deg": 0.7, "clock_s": 0.1}
FIRST_GATE = {"range_m": 100.0, "azimuth_deg": 25.0, "elevation_deg": 10.0}   # перший прохід: ще нічого не поправлено
GATE_SIGMA = 4.0     # наступні проходи: нев'язка не більша за стільки σ датчика
RADAR_FIELDS = ("range_m", "azimuth_deg", "elevation_deg")


class Path3D:
    """Еталонний шлях [(t, x, y, z), ...]: лінійна інтерполяція; у розривах довших за max_gap_s і за краями позиції немає."""

    def __init__(self, rows: Floats | Sequence[Sequence[float]], max_gap_s: float = 5.0) -> None:
        a = np.asarray(rows, float)
        self.rows = a[np.argsort(a[:, 0], kind="stable")]
        self.max_gap_s = max_gap_s

    def __call__(self, t: Floats) -> tuple[Floats, NDArray[np.bool_]]:
        """(позиції (n, 3), чи є еталон на цю мить)."""
        ts = self.rows[:, 0]
        pos = np.column_stack([np.interp(t, ts, self.rows[:, k]) for k in (1, 2, 3)])
        i = np.clip(np.searchsorted(ts, t), 1, max(len(ts) - 1, 1))
        ok = (t >= ts[0]) & (t <= ts[-1]) & (ts[np.minimum(i, len(ts) - 1)] - ts[i - 1] <= self.max_gap_s)
        return pos, ok


@dataclass
class Registration:
    value: dict[str, float]        # поправки: зсув позиції, зсуви вимірювань (вимірювання мінус істина), годинник
    std: dict[str, float]          # апостеріорна σ кожної
    determined: dict[str, bool]    # чи досить мала σ, щоб поправці вірити
    used: int                      # вимірювань, що збіглися з еталоном
    total: int
    rms_before: dict[str, float]   # СКВ нев'язок тих самих вимірювань без поправок
    rms_after: dict[str, float]


def register(kind: str, position: Sequence[float], ts: Floats, z: Floats, path: Path3D, *, sigma: Sequence[float],
             latency_s: float = 0.0, prop_speed: float = 0.0, gps_m: float = GPS_M) -> Registration:
    """kind: "radar" (z: дальність м, компасний азимут °, кут місця °) або "bearing" (z: компасний азимут °).
    position: [x, y, z] із конфігу; sigma: СКВ вимірювання в тих самих одиницях; latency_s: уже відома затримка;
    prop_speed: швидкість сигналу для мікрофона (0 = миттєвий). ts: мітки подій. gps_m: сталий зсув еталону (1σ, м; з RTK ~0).
    clock_s: на скільки мітка датчика пізніша за справжній момент вимірювання понад latency_s."""
    radar = kind == "radar"
    fields = RADAR_FIELDS if radar else ("azimuth_deg",)
    names = ["east_m", "north_m", *(["range_bias_m"] if radar else []), "azimuth_bias_deg",
             *(["elevation_bias_deg"] if radar else []), "clock_s"]
    base = np.zeros(3)
    base[:len(position)] = position
    ts = np.asarray(ts, float)
    z = np.asarray(z, float).reshape(len(ts), len(fields))
    sig = np.asarray(sigma, float)
    prior = np.array([PRIOR[n] for n in names])
    angle = np.array([f == "azimuth_deg" for f in fields])

    def residuals(p: Floats, idx: NDArray[np.intp]) -> tuple[Floats, NDArray[np.bool_]]:
        """(нев'язки (n, dim) у фізичних одиницях, чи був еталон)."""
        par = dict(zip(names, p, strict=True))
        s = base + np.array([par["east_m"], par["north_m"], 0.0])
        arrive = ts[idx] - latency_s - par["clock_s"]
        emit = arrive
        if prop_speed:
            for _ in range(6):
                emit = arrive - np.linalg.norm(path(emit)[0] - s, axis=1) / prop_speed
        pos, ok = path(emit)
        d = pos - s
        az = np.degrees(np.arctan2(d[:, 0], d[:, 1])) + par["azimuth_bias_deg"]
        if radar:
            pred = np.column_stack([np.linalg.norm(d, axis=1) + par["range_bias_m"], az,
                                    np.degrees(np.arctan2(d[:, 2], np.hypot(d[:, 0], d[:, 1]))) + par["elevation_bias_deg"]])
        else:
            pred = az[:, None]
        res = z[idx] - pred
        res[:, angle] = (res[:, angle] + 180.0) % 360.0 - 180.0
        return res, ok

    def fit(p0: Floats, idx: NDArray[np.intp], loss: str):
        def cost(p: Floats) -> Floats:
            return np.concatenate([(residuals(p, idx)[0] / sig).ravel(), p / prior])
        return least_squares(cost, p0, loss=loss, f_scale=2.0, x_scale=prior)

    p = np.zeros(len(names))
    everything = np.arange(len(ts))
    gate = np.array([FIRST_GATE[f] for f in fields])
    for round_ in range(4):
        res, ok = residuals(p, everything)
        idx = np.flatnonzero(ok & np.all(np.abs(res) <= gate, axis=1))
        if len(idx) < MIN_USED:
            raise ValueError(f"замало вимірювань, що збігаються з еталоном: {len(idx)} з {len(ts)} (треба {MIN_USED}); "
                             "перевірте годинники, позицію датчика й чи був дрон у його полі")
        sol = fit(p, idx, "cauchy" if round_ < 3 else "linear")
        p = sol.x
        gate = GATE_SIGMA * sig

    data = (residuals(p, idx)[0] / sig).ravel()
    chi2 = float(data @ data) / max(len(data) - len(names), 1)   # шум датчика більший за заявлений: σ поправок теж
    jac = sol.jac.copy()
    jac[:len(data)] /= np.sqrt(max(chi2, 1.0))
    std = np.sqrt(np.diag(np.linalg.inv(jac.T @ jac)))
    std[:2] = np.hypot(std[:2], gps_m)   # сталий зсув еталону з даних не видно, а в позицію він переходить повністю

    def rms(q: Floats) -> dict[str, float]:
        r = residuals(q, idx)[0]
        return {f: float(np.sqrt(np.mean(r[:, k] ** 2))) for k, f in enumerate(fields)}

    return Registration(value={n: float(v) for n, v in zip(names, p, strict=True)},
                        std={n: float(v) for n, v in zip(names, std, strict=True)},
                        determined={n: bool(v <= NEEDED[n]) for n, v in zip(names, std, strict=True)}, used=len(idx), total=len(ts),
                        rms_before=rms(np.zeros(len(names))), rms_after=rms(p))
