"""Стенд для дрона з кільцевим крилом: за скільки секунд до удару система піднімає тривогу, якщо дрон тихий, летить без радіо
(оптоволокно) чи погано видний радару.

Що з цього дрона невідомо (гучність, радіо, розмір), стенд не вгадує, а проганяє сіткою (fusion.motion.RING і
ring_wing_targets): тихіше на 0, 10, 20 дБ від еталонного дрона, на якого відкалібровано мікрофон; радіо чи оптоволокно;
клас розміру для радара. Набори датчиків: стандартний стенд симулятора з радаром і той самий без радара (RF і мікрофон),
бо радар дорогий і є не всюди.

Прогін іде через справжній Engine, як у dronewatch-eval: тривога та сама, що побачив би оператор (трек підтверджений, прожив
min_age_s, у зоні радара є свіжа детекція радара). Попередження: від першої справжньої тривоги на дрон до удару. Відстань:
скільки метрів по горизонталі дронові лишалось до точки удару в мить тривоги.

Це симулятор, а не вимірювання на справжніх датчиках: дальності датчиків і закон спадання сигналу ті самі, що в
fusion.detection, і їх варто звірити з полем.

    python -m dronewatch.service.ring_bench [--seeds 10] [--drones 4]"""
import argparse
import statistics
import sys
import time
from typing import Any

import numpy as np

from dronewatch.fusion.models import Sensor
from dronewatch.fusion.motion import ring_wing_targets
from dronewatch.fusion.sim import default_sensors
from dronewatch.service.evaluate import evaluate_files, simulate_recording, truth_set

SENSOR_SETS = {"full": "радар + RF + мікрофон", "no-radar": "RF + мікрофон"}
QUIET_DB = (0.0, 10.0, 20.0)
SIZES_WITH_RADAR = ("nano", "micro", "mini")


def sensors_for(key: str) -> list[Sensor]:
    sensors = default_sensors()
    return sensors if key == "full" else [s for s in sensors if s.kind != "radar"]


def bench(sensors: str, *, size: str = "micro", quiet_db: float = 0.0, fiber: bool = False, seed: int = 1,
          n: int = 4) -> list[dict[str, Any]]:
    """Один прогін: n заходів на об'єкт. На кожен дрон: попередження, с, і відстань до удару в мить тривоги, м (None: тривоги не було)."""
    targets = ring_wing_targets(n, seed, size=size, quiet_db=quiet_db, fiber=fiber)
    duration = max(float(tg.wp[-1, 0]) for tg in targets) + 5.0
    events, rows, used = simulate_recording(targets=targets, sensors=sensors_for(sensors), duration=duration, seed=seed)
    warning = evaluate_files(events, truth_set(rows), sensors=used)["warning_s"]
    out = []
    for tg in targets:
        w = warning.get(tg.name)
        impact = tg.wp[-1]
        alarm_m = None if w is None else float(np.linalg.norm(tg.pos(float(impact[0]) - w)[:2] - impact[1:3]))
        out.append({"name": tg.name, "warning_s": w, "alarm_m": alarm_m})
    return out


def summarize(drones: list[dict[str, Any]]) -> dict[str, Any]:
    warned = [d for d in drones if d["warning_s"] is not None]
    ws = [d["warning_s"] for d in warned]
    return {"drones": len(drones), "alarmed": len(warned),
            "warning_median_s": statistics.median(ws) if ws else None, "warning_min_s": min(ws) if ws else None,
            "alarm_m_median": statistics.median(d["alarm_m"] for d in warned) if warned else None}


def grid() -> list[tuple[str, str, bool, float]]:
    """(датчики, розмір, оптоволокно, тихіше на дБ). Без радара розмір нічого не міняє, тож один."""
    return [(key, size, fiber, q) for key in SENSOR_SETS for size in (SIZES_WITH_RADAR if key == "full" else ("micro",))
            for fiber in (False, True) for q in QUIET_DB]


def _fmt(v: float | None, unit: str = "") -> str:
    return "-" if v is None else f"{v:.0f}{unit}"


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):   # Windows: у каналі кодування за замовчуванням не вміє українську
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seeds", type=int, default=10)
    ap.add_argument("--drones", type=int, default=4, help="заходів на прогін")
    a = ap.parse_args(argv)
    print(f"{a.seeds} прогонів по {a.drones} заходи на рядок. Попередження: від першої тривоги до удару.\n")
    head = (f"{'датчики':<24}{'розмір':>8}{'зв`язок':>13}{'тихіше, дБ':>12}{'з тривогою':>12}{'медіана, с':>12}{'найгірше, с':>13}"
            f"{'відстань, м':>13}")
    print(head)
    print("-" * len(head))
    for key, size, fiber, q in grid():
        t0 = time.time()
        r = summarize([d for seed in range(1, a.seeds + 1) for d in bench(key, size=size, quiet_db=q, fiber=fiber, seed=seed,
                                                                         n=a.drones)])
        link = "оптоволокно" if fiber else "радіо"
        print(f"{SENSOR_SETS[key]:<24}{size if key == 'full' else '-':>8}{link:>13}{q:>12.0f}{r['alarmed']:>6} з {r['drones']:<3}"
              f"{_fmt(r['warning_median_s']):>12}{_fmt(r['warning_min_s']):>13}{_fmt(r['alarm_m_median']):>13}"
              f"   ({time.time() - t0:.0f} с)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
