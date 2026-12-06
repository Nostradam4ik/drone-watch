"""Стенд точності: відома істинна траєкторія -> повний конвеєр (симуляція датчиків, трекер) -> реальна похибка позиції
проти теоретичної межі з service.accuracy для тієї самої точки. Показує, наскільки карті точності можна вірити і де трекер
гірший за межу (маневри, підтвердження треку, хибні детекції) чи кращий (усереднення в часі).

    python -m dronewatch.fusion.accuracy_bench [--seeds 5] [--scenario "базовий, ідеальні датчики"]"""
import argparse
from typing import Any

import numpy as np
from scipy.optimize import linear_sum_assignment

from dronewatch.fusion.run import MATCH_GATE, SCENARIOS
from dronewatch.fusion.sim import default_sensors, reference_flight_calibration, simulate
from dronewatch.fusion.tracker import Tracker
from dronewatch.service.accuracy import position_sigma


def bench(scenario: str, seed: int) -> dict[str, Any]:
    """Похибки (горизонтальна й вертикальна, м) і теоретичні межі для кожної пари «ціль-трек» за всі кроки, плюс пропуски."""
    cfg = SCENARIOS[scenario]
    sensors, targets = default_sensors(cfg["realistic"]), cfg["targets"]()
    if cfg.get("lat"):
        for s in sensors:
            s.latency_comp = s.latency
    if cfg.get("ref"):
        reference_flight_calibration(sensors, seed=1000 + seed)
    tracker = Tracker(sensors, online_bias=cfg.get("online", False))
    eh: list[float] = []
    ev: list[float] = []
    ph: list[float] = []
    pv: list[float] = []
    missed = steps = 0
    for t, dets, truth in simulate(sensors, targets, duration=cfg["dur"], seed=seed):
        tracker.step(t, dets)
        conf = tracker.confirmed()
        names = list(truth)
        steps += len(names)
        if not names:
            continue
        used = 0
        if conf:
            cost = np.array([[np.linalg.norm(tr.x[:3] - truth[n]) for n in names] for tr in conf])
            for i, j in zip(*linear_sum_assignment(cost), strict=True):
                if cost[i, j] > MATCH_GATE:
                    continue
                used += 1
                d = conf[i].x[:3] - truth[names[j]]
                p = truth[names[j]]
                seen = [np.array([bool(np.linalg.norm(p - s.pos) <= s.max_range and s.in_fov(p))]) for s in sensors]
                h, v = position_sigma(sensors, seen, np.array([p[0]]), np.array([p[1]]), float(p[2]))
                if np.isfinite(h[0]):
                    eh.append(float(np.hypot(d[0], d[1])))
                    ev.append(abs(float(d[2])))
                    ph.append(float(h[0]))
                    pv.append(float(v[0]))
        missed += len(names) - used
    return {"eh": eh, "ev": ev, "ph": ph, "pv": pv, "missed": missed, "steps": steps}


def summarize(runs: list[dict[str, Any]]) -> dict[str, float]:
    eh = np.concatenate([r["eh"] for r in runs])
    ev = np.concatenate([r["ev"] for r in runs])
    ph = np.concatenate([r["ph"] for r in runs])
    pv = np.concatenate([r["pv"] for r in runs])
    rms = lambda a: float(np.sqrt(np.mean(np.square(a))))   # noqa: E731
    return {"h_actual": rms(eh), "h_bound": rms(ph), "h_ratio": rms(eh) / rms(ph), "v_actual": rms(ev), "v_bound": rms(pv),
            "v_ratio": rms(ev) / rms(pv), "within_2sigma_h": float(np.mean(eh <= 2 * ph)),
            "missed_pct": 100 * sum(r["missed"] for r in runs) / sum(r["steps"] for r in runs)}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", type=int, default=5)
    ap.add_argument("--scenario", default=None)
    a = ap.parse_args()
    for name in [a.scenario] if a.scenario else list(SCENARIOS):
        r = summarize([bench(name, s) for s in range(1, a.seeds + 1)])
        print(f"{name:<36} гориз. {r['h_actual']:6.1f} м (межа {r['h_bound']:6.1f}, x{r['h_ratio']:.2f}) | "
              f"висота {r['v_actual']:6.1f} м (межа {r['v_bound']:6.1f}, x{r['v_ratio']:.2f}) | "
              f"у 2σ: {100 * r['within_2sigma_h']:.0f}% | пропуск {r['missed_pct']:.1f}%")
