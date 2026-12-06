"""Стенд хибних тривог: скільки тривог на годину дають випадкові хибні відмітки й птахи, і чи не заважають птахи бачити дронів.

Прогін іде через справжній Engine, як у dronewatch-eval (керований годинник, події з heartbeat, одна зона на все покриття),
тож тривога тут та сама, що побачив би оператор: трек підтверджений, прожив min_age_s, у зоні радара є свіжа детекція радара.
Птахи з fusion.sim.bird_targets: радар бачить їх так само, як дрони (ЕПР одного порядку), RF і акустика не чують.

Густота птахів (--birds, груп на годину) це припущення: на справжньому місці її треба порахувати. Тому стенд показує й те,
що від густоти не залежить: частку птахів, що дали тривогу, і скільки тривог дає один птах. Хибних тривог на годину
пропорційно густоті.

    python -m dronewatch.service.alarm_bench [--hours 1] [--birds 60] [--seeds 3]"""
import argparse
import sys
import time
from typing import Any

from dronewatch.fusion.metrics import CLUTTER, DRONE, poisson_ci
from dronewatch.service.evaluate import evaluate_files, simulate_recording, truth_set

SWARM_S = 110.0     # тривалість сценарію рою
DENSE = 10.0        # у сценарії «рій серед птахів» птахів у стільки разів густіше: за 110 с інакше пролетить одна-дві групи


def scenarios(hours: float, birds: float) -> dict[str, dict[str, Any]]:
    return {
        "хибні відмітки, без птахів": {"targets": "none", "birds": 0.0, "duration": 3600 * hours},
        f"птахи, {birds:g} груп/год": {"targets": "none", "birds": birds, "duration": 3600 * hours},
        "рій, без птахів": {"targets": "swarm", "birds": 0.0, "duration": SWARM_S},
        f"рій серед птахів, {DENSE * birds:g} груп/год": {"targets": "swarm", "birds": DENSE * birds, "duration": SWARM_S},
    }


def bench(targets: str, birds: float, duration: float, seed: int) -> dict[str, Any]:
    events, rows, sensors = simulate_recording(targets=targets, duration=duration, seed=seed, birds_per_hour=birds)
    return evaluate_files(events, truth_set(rows), sensors=sensors)


def summarize(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Сумує прогони: тривоги й години складаються, тож частота й інтервал рахуються по всіх прогонах разом."""
    hours = sum(r["hours"] for r in runs)
    by = {k: sum(r["alarms_by"].get(k, 0) for r in runs) for k in (DRONE, "bird", CLUTTER)}
    false = sum(r["false_alarms"] for r in runs)
    lo, hi = poisson_ci(false)
    birds = sum(r["other_targets"].get("bird", 0) for r in runs)
    alarmed = sum(r["other_alarmed"].get("bird", 0) for r in runs)
    drones = sum(r["truth_targets"] for r in runs)
    with_drones = [r for r in runs if r["truth_targets"]]
    return {
        "hours": hours, "false_alarms": false, "by": by,
        "per_hour": false / hours if hours else float("nan"), "ci95": (lo / hours, hi / hours) if hours else (float("nan"),) * 2,
        "birds": birds, "birds_alarmed_pct": 100 * alarmed / birds if birds else float("nan"),
        "alarms_per_bird": by["bird"] / birds if birds else float("nan"),
        "drones": drones, "never_found": sum(r.get("never_found", 0) for r in runs),
        "missed_pct": sum(r["missed_pct"] for r in with_drones) / len(with_drones) if with_drones else float("nan"),
    }


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):   # Windows: у каналі кодування за замовчуванням не вміє українську
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--hours", type=float, default=1.0, help="годин симуляції на прогін для сценаріїв без дронів")
    ap.add_argument("--birds", type=float, default=60.0, help="груп птахів на годину (припущення: порахуйте на своєму місці)")
    ap.add_argument("--seeds", type=int, default=3)
    a = ap.parse_args(argv)
    print(f"{a.seeds} прогонів на сценарій. Хибна тривога: у мить тривоги ближче 60 м не було дрона.\n")
    head = (f"{'сценарій':<32}{'год':>6}{'хибні: птахи':>14}{'відмітки':>10}{'за годину (95 %)':>24}"
            f"{'птахів із тривогою':>20}{'тривог/птах':>13}{'дрони: не знайд.':>18}{'пропуск %':>11}")
    print(head)
    print("-" * len(head))
    for name, sc in scenarios(a.hours, a.birds).items():
        t0 = time.time()
        r = summarize([bench(sc["targets"], sc["birds"], sc["duration"], seed) for seed in range(1, a.seeds + 1)])
        birds = f"{r['birds_alarmed_pct']:.0f} % з {r['birds']}" if r["birds"] else "-"
        per_bird = f"{r['alarms_per_bird']:.1f}" if r["birds"] else "-"
        drones = f"{r['never_found']} з {r['drones']}" if r["drones"] else "-"
        missed = f"{r['missed_pct']:.1f}" if r["drones"] else "-"
        lo, hi = r["ci95"]
        rate = f"{r['per_hour']:.1f} ({lo:.1f}-{hi:.1f})"
        print(f"{name:<32}{r['hours']:>6.2f}{r['by']['bird']:>14}{r['by'][CLUTTER]:>10}{rate:>24}{birds:>20}{per_bird:>13}"
              f"{drones:>18}{missed:>11}   ({time.time() - t0:.0f} с)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
