#!/usr/bin/env python3
"""Оцінка якості трекінгу на записі подій датчиків: OSPA, RMSE, частка хибних треків, пропуски, перемикання ID.

Запис це JSONL: кожен рядок одна подія у тому ж вигляді, що `POST /api/events` (sensor_id, ts, azimuth_deg, range_m,
elevation_deg, за потреби drone_model чи heartbeat). Події подаються в той самий `Engine`, що й у сервісі (керований годинник,
без мережі й потоків), тож міряється справжній код, а не окрема копія трекера.

Еталон (де цілі були насправді) необов'язковий, теж JSONL: {"t": ts, "id": "gps1", "x": м, "y": м, "z": м} у системі
координат датчиків (схід, північ, вгору від точки (0, 0)); z можна опустити; "kind" (необовʼязково) каже, що це не дрон
("bird"). Без еталону рахується лише те, що від нього не залежить (скільки треків, як довго жили, скільки «мигаючих»,
скільки тривог). OSPA без еталону не буває, і звіт це прямо каже. Запис, де напевно не літав жоден дрон (--no-drones), дає
хибні тривоги на годину без еталону: там кожна тривога хибна.

    dronewatch-eval simulate --out rec/ --scenario swarm --seed 1          # згенерувати запис із симулятора (еталон відомий)
    dronewatch-eval simulate --out quiet/ --scenario none --birds 60 --duration 3600   # година без дронів, з птахами
    dronewatch-eval run --events rec/events.jsonl --truth rec/truth.jsonl --sim-sensors ideal
    dronewatch-eval run --events flight.jsonl --truth gps.jsonl --config deploy/config.yaml --json report.json
    dronewatch-eval run --events day.jsonl --no-drones --config deploy/config.yaml       # доба без польотів: хибні тривоги

Запис із симулятора потрібен для перевірки самих метрик і для порівняння версій трекера; це НЕ оцінка на справжніх датчиках."""
import argparse
import json
import math
import re
import sys
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import numpy as np

from dronewatch.fusion.metrics import CLUTTER, DRONE, Scorer, TruthSet
from dronewatch.fusion.models import Sensor
from dronewatch.fusion.motion import maneuver_targets, ring_wing_targets
from dronewatch.fusion.sim import Target, bird_targets, default_sensors, default_targets, simulate, swarm_targets
from dronewatch.service import config
from dronewatch.service.engine import Engine, Zone, math_to_compass
from dronewatch.service.terrain import Terrain

BASE_TS = 1_760_000_000.0   # початок епохи для записів із симулятора


class EvalError(Exception):
    """Помилка вхідних даних: повідомлення вказує файл і рядок."""


class _Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _jsonl(path: Path) -> Iterable[tuple[int, dict[str, Any]]]:
    try:
        with path.open(encoding="utf-8") as f:
            for n, line in enumerate(f, 1):
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except ValueError as e:
                    raise EvalError(f"{path}:{n}: не JSON ({e})") from None
                if not isinstance(obj, dict):
                    raise EvalError(f"{path}:{n}: очікується JSON-обʼєкт")
                yield n, obj
    except OSError as e:
        raise EvalError(f"{path}: {e.strerror or e}") from None


def _num(obj: dict[str, Any], key: str, where: str, *, default: float | None = None) -> float:
    v = obj.get(key, default)
    if isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v):
        raise EvalError(f"{where}: поле {key!r} має бути скінченним числом")
    return float(v)


def read_events(path: Path) -> list[dict[str, Any]]:
    events = []
    for n, e in _jsonl(path):
        _num(e, "ts", f"{path}:{n}")
        if not isinstance(e.get("sensor_id"), str):
            raise EvalError(f"{path}:{n}: потрібне рядкове поле 'sensor_id'")
        events.append(e)
    if not events:
        raise EvalError(f"{path}: у записі немає жодної події")
    events.sort(key=lambda e: e["ts"])
    return events


def read_truth(path: Path, offset_s: float = 0.0, max_gap_s: float = 5.0) -> TruthSet:
    """Поле `kind` необовʼязкове: тип цілі (`drone` за замовчуванням, `bird`, `car`...). Не дрон у метриках не ціль, а
    причина хибних треків і тривог."""
    rows = []
    kinds: dict[str, str] = {}
    for n, r in _jsonl(path):
        where = f"{path}:{n}"
        if not isinstance(r.get("id"), str):
            raise EvalError(f"{where}: потрібне рядкове поле 'id'")
        kind = r.get("kind", DRONE)
        if not isinstance(kind, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,19}", kind) or kind in (CLUTTER, "unknown"):
            raise EvalError(f"{where}: поле 'kind' має бути коротким словом латиницею (drone, bird, ...)")
        if kinds.setdefault(r["id"], kind) != kind:
            raise EvalError(f"{where}: ціль {r['id']!r} уже була з kind {kinds[r['id']]!r}")
        rows.append((_num(r, "t", where) + offset_s, r["id"], _num(r, "x", where), _num(r, "y", where), _num(r, "z", where, default=0.0)))
    if not rows:
        raise EvalError(f"{path}: еталон порожній")
    return TruthSet(rows, max_gap_s, kinds)


# ---------- запис із симулятора ----------
def reach_m(sensors: Iterable[Sensor], kind: str | None = None) -> float:
    """Найдальша точка, яку бачить хоч один датчик (типу kind, якщо задано), м від (0, 0)."""
    return max((float(np.linalg.norm(s.pos[:2])) + s.max_range for s in sensors if kind is None or s.kind == kind), default=0.0)


def simulate_recording(*, targets: str | list[Target] = "swarm", realistic: bool = False, duration: float = 110.0, dt: float = 0.5,
                       seed: int = 1, birds_per_hour: float = 0.0,
                       sensors: list[Sensor] | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[Sensor]]:
    """(події, еталон, датчики) симулятора. Події такі, як їх слав би справжній пристрій, разом із heartbeat на кожен скан.
    targets: swarm, base, maneuver (швидкості моделей, дуги, зависання: fusion.motion), ring (заходи дронів із кільцевим
    крилом на об'єкт, до удару: fusion.motion.ring_wing_targets), none (дронів немає: лише хибні відмітки й птахи) або
    готовий список цілей. birds_per_hour: груп птахів на годину (sim.bird_targets) у колі дальності радарів; в еталоні
    вони з kind=bird. sensors: свій набір датчиків замість default_sensors(realistic)."""
    sensors = default_sensors(realistic) if sensors is None else sensors
    by_name = {s.name: s for s in sensors}
    makers: dict[str, Callable[[], list[Target]]] = {"swarm": swarm_targets, "base": default_targets,
                                                    "maneuver": maneuver_targets, "ring": ring_wing_targets, "none": list}
    tg: list[Target] = makers[targets]() if isinstance(targets, str) else list(targets)
    if birds_per_hour > 0:
        tg += bird_targets(duration, birds_per_hour, radius=reach_m(sensors, "radar"), seed=seed)
    kinds = {x.name: x.kind for x in tg}
    events: list[dict[str, Any]] = []
    truth: list[dict[str, Any]] = []
    for t, dets, tr in simulate(sensors, tg, duration=duration, dt=dt, seed=seed):
        ts = round(BASE_TS + float(t), 3)
        events += [{"sensor_id": s.name, "ts": ts, "heartbeat": True} for s in sensors]
        for name, z in dets:
            if by_name[name].kind == "radar":
                events.append({"sensor_id": name, "ts": ts, "range_m": round(float(z[0]), 2),
                               "azimuth_deg": round(math_to_compass(float(z[1])), 3), "elevation_deg": round(math.degrees(float(z[2])), 3)})
            else:
                events.append({"sensor_id": name, "ts": ts, "azimuth_deg": round(math_to_compass(float(z[0])), 3)})
        truth += [{"t": ts, "id": n, "x": round(float(p[0]), 2), "y": round(float(p[1]), 2), "z": round(float(p[2]), 2),
                   **({} if kinds[n] == DRONE else {"kind": kinds[n]})} for n, p in tr.items()]
    return events, truth, sensors


def truth_set(rows: list[dict[str, Any]], max_gap_s: float = 5.0) -> TruthSet:
    """Еталон із рядків simulate_recording без запису у файл (той самий зміст, що дав би read_truth)."""
    return TruthSet([(r["t"], r["id"], r["x"], r["y"], r["z"]) for r in rows], max_gap_s,
                    {r["id"]: r["kind"] for r in rows if "kind" in r})


def write_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n")


# ---------- прогін ----------
def replay(engine: Engine, clock: _Clock, events: list[dict[str, Any]], truth: TruthSet | None, scorer: Scorer, *,
           scan_dt: float, synthetic_heartbeat: bool = False) -> dict[str, Any]:
    """Подає події в рушій по сканах (подія потрапляє в перший скан, чий час не раніший за її мітку) і після кожного скану
    віддає скорерові підтверджені треки (ті, що оператор бачить живими), тривоги цього скану та еталон на цей момент."""
    t0 = events[0]["ts"]
    buckets: dict[int, list[dict[str, Any]]] = {}
    for e in events:
        buckets.setdefault(max(0, math.ceil((e["ts"] - t0) / scan_dt - 1e-9)), []).append(e)
    last = max(buckets)
    seen = sorted({e["sensor_id"] for e in events if e["sensor_id"] in engine.sensors})
    for k in range(last + 1):
        t = t0 + k * scan_dt
        clock.now = t
        batch = buckets.get(k, [])
        if synthetic_heartbeat:
            batch = batch + [{"sensor_id": sid, "ts": t, "heartbeat": True} for sid in seen]
        engine.ingest(batch)
        alerts = engine.tick()
        live = {tr.id: np.array(tr.x[:3], float) for tr in engine.tracker.confirmed() if tr.misses <= engine.max_coast}
        scorer.step(t, live, truth.at(t) if truth is not None else {}, alarms=[a["track_id"] for a in alerts],
                    truth_present=truth is not None)
    out = scorer.summary()
    out["terrain"] = engine.ground is not None
    out["terrain_error"] = engine.terrain_error
    out["events"] = {"in_file": len(events), "accepted": engine.stats["events_in"], "heartbeats": engine.stats["heartbeats"],
                     "rejected": engine.stats["events_rejected"], "dropped": engine.stats["events_dropped"]}
    out["duration_s"] = round(last * scan_dt, 1)
    return out


def engine_for(sensors: list[Sensor], clock: _Clock, *, scan_dt: float, cfg: config.Config | None = None) -> Engine:
    """Рушій для прогону: у памʼяті, без ключів датчиків (запис уже «прийнятий»), параметри трекінгу й зони з конфігу, якщо
    він є. Без конфігу зона одна, на все покриття датчиків: тривогою стає кожна ціль, що пройшла фільтри тривоги (верхня межа)."""
    if cfg is None:
        return Engine(sensors, [Zone("покриття", reach_m(sensors), "WARNING")], db_path=":memory:", scan_dt=scan_dt, clock=clock)
    origin = (cfg.origin.lat, cfg.origin.lon)
    terrain, terrain_error = None, None
    if cfg.mode == "live" and Path(cfg.map.dem).is_file():
        try:
            terrain = Terrain.load(Path(cfg.map.dem), origin)
        except Exception as exc:
            terrain_error = f"{cfg.map.dem}: {exc}"
    return Engine(sensors, config.build_zones(cfg), db_path=":memory:", scan_dt=scan_dt, min_age_s=cfg.alerts.min_age_s,
                  require_radar=cfg.alerts.require_radar_in_cover, max_coast=cfg.alerts.max_coast_scans,
                  sensor_timeout_s=cfg.sensor_timeout_s, max_events_per_sensor=cfg.max_events_per_sensor_scan,
                  max_tracks=cfg.max_tracks, origin=origin, clock=clock, terrain=terrain, terrain_error=terrain_error)


def evaluate_files(events: list[dict[str, Any]], truth: TruthSet | None, *, sensors: list[Sensor], cfg: config.Config | None = None,
                   scan_dt: float = 0.5, cutoff: float = 100.0, p: float = 2.0, gate: float = 60.0, dim: int = 2,
                   synthetic_heartbeat: bool = False) -> dict[str, Any]:
    clock = _Clock(events[0]["ts"])
    engine = engine_for(sensors, clock, scan_dt=scan_dt, cfg=cfg)
    scorer = Scorer(cutoff=cutoff, p=p, gate=gate, dim=dim, kinds=dict(truth.kinds) if truth is not None else {})
    return replay(engine, clock, events, truth, scorer, scan_dt=scan_dt, synthetic_heartbeat=synthetic_heartbeat)


# ---------- звіт і CLI ----------
def format_report(r: dict[str, Any]) -> str:
    ev = r["events"]
    lines = [f"Запис: {ev['in_file']} рядків (прийнято подій {ev['accepted']}, heartbeat {ev['heartbeats']}), "
             f"{r['scans']} сканів, {r['duration_s']} с"]
    if r.get("terrain_error"):
        lines.append(f"УВАГА: рельєф не враховано: {r['terrain_error']}")
    if ev["rejected"] or ev["dropped"]:
        lines.append(f"УВАГА: відхилено {ev['rejected']}, відкинуто стелею {ev['dropped']} подій (невідомий датчик, невалідні поля?)")
    lines.append(f"Треки: усього {r['tracks_total']}, разом максимум {r['tracks_peak']}, "
                 f"«мигаючих» (<{r['params']['flicker_s']:g} с) {r['flicker_tracks']}, середня тривалість {r['mean_track_life_s']:.1f} с")
    lines.append(f"Тривоги: {r['alarms']}" + (f", {r['alarms_per_hour']:.1f} за годину" if r["hours"] > 0 else ""))
    if not r["has_truth"]:
        lines.append("Еталону немає: OSPA, RMSE, частка хибних треків, пропуски й хибні тривоги не рахуються (потрібен --truth).")
        return "\n".join(lines)
    pr = r["params"]
    if not r["truth_targets"]:   # дронів не було: точність і пропуски не мають сенсу, лишаються хибні треки й тривоги
        lines += [f"Дронів у записі не було. Привʼязка ≤{pr['gate_m']:g} м, {pr['dim']}D",
                  f"  хибні треки     {r['false_tracks']} з {r['tracks_total']}"]
    else:
        lines += _drone_lines(r, pr)
    lines.append(format_alarms(r))
    others = r["other_targets"]
    if others:
        alarmed = r["other_alarmed"]
        lines.append("  не дрони в еталоні: " + ", ".join(
            f"{_KIND_UK.get(k, k)} {n} (тривогу дали {alarmed.get(k, 0)}, {100 * alarmed.get(k, 0) / n:.0f} %)" for k, n in others.items())
            + f"; треків на них {r['other_tracks']}")
    return "\n".join(lines)


def _drone_lines(r: dict[str, Any], pr: dict[str, Any]) -> list[str]:
    return [
        f"Еталон: {r['truth_targets']} цілей. Параметри: c={pr['cutoff_m']:g} м, p={pr['p']:g}, привʼязка ≤{pr['gate_m']:g} м, "
        f"{pr['dim']}D",
        f"  OSPA            {r['ospa_mean']:7.1f} м   (лише кадри з ціллю чи треком: {r['ospa_mean_busy']:.1f})",
        f"    положення     {r['ospa_loc']:7.1f} м",
        f"    кількість     {r['ospa_card']:7.1f} м",
        f"  RMSE            {r['rmse_m']:7.1f} м",
        f"  пропуски        {r['missed_pct']:7.1f} %",
        f"  хибні треки     {r['false_tracks']} з {r['tracks_total']} ({r['false_track_pct']:.1f} %); "
        f"кадрів хибних {r['false_track_scan_pct']:.1f} %",
        f"  перемикань ID   {r['id_switches']}",
        f"  час до підтвердження {r['time_to_confirm_s']:.1f} с, не знайдено цілей {r['never_found']}",
    ]


_KIND_UK = {DRONE: "дрони", "bird": "птахи", CLUTTER: "хибні відмітки", "unknown": "невідомо"}


def format_alarms(r: dict[str, Any]) -> str:
    """Рядок про хибні тривоги: скільки, через що, скільки за годину з 95% інтервалом."""
    by = {k: n for k, n in r["alarms_by"].items() if k != DRONE and n}
    why = ", ".join(f"{_KIND_UK.get(k, k)} {n}" for k, n in by.items())
    if r["hours"] <= 0:
        return f"  хибні тривоги   {r['false_alarms']}" + (f" ({why})" if why else "")
    lo, hi = r["false_alarms_per_hour_ci95"]
    return (f"  хибні тривоги   {r['false_alarms']}" + (f" ({why})" if why else "") +
            f"; {r['false_alarms_per_hour']:.1f} за годину (95 %: {lo:.1f}-{hi:.1f}), справжніх тривог {r['alarms_by'].get(DRONE, 0)}")


def _cmd_run(a: argparse.Namespace) -> int:
    events = read_events(Path(a.events))
    truth = read_truth(Path(a.truth), a.truth_offset, a.max_gap) if a.truth else TruthSet([]) if a.no_drones else None
    cfg = config.load(a.config) if a.config else None
    sensors = config.build_sensors(cfg) if cfg is not None else default_sensors(a.sim_sensors == "realistic")
    scan_dt = a.scan_dt or (cfg.scan_dt if cfg else 0.5)
    result = evaluate_files(events, truth, sensors=sensors, cfg=cfg, scan_dt=scan_dt, cutoff=a.cutoff, p=a.p, gate=a.gate,
                            dim=a.dim, synthetic_heartbeat=a.synthetic_heartbeat)
    print(format_report(result))
    if a.json:
        Path(a.json).write_text(json.dumps(result, ensure_ascii=False, indent=2, default=float), encoding="utf-8")
    return 0


def _cmd_simulate(a: argparse.Namespace) -> int:
    events, truth, _ = simulate_recording(targets=a.scenario, realistic=a.realistic, duration=a.duration, dt=a.scan_dt, seed=a.seed,
                                          birds_per_hour=a.birds)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    write_jsonl(out / "events.jsonl", events)
    write_jsonl(out / "truth.jsonl", truth)
    sensors = "realistic" if a.realistic else "ideal"
    known = f"--truth {out / 'truth.jsonl'}" if truth else "--no-drones"   # порожній еталон: у записі нікого не було
    print(f"Записано {len(events)} подій і {len(truth)} точок еталону в {out}\n"
          f"Оцінити: dronewatch-eval run --events {out / 'events.jsonl'} {known} --sim-sensors {sensors} --scan-dt {a.scan_dt:g}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="dronewatch-eval", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="оцінити запис подій")
    r.add_argument("--events", required=True, help="JSONL із подіями датчиків")
    known = r.add_mutually_exclusive_group()
    known.add_argument("--truth", help="JSONL з еталоном (де цілі були насправді); без нього лише статистика треків")
    known.add_argument("--no-drones", action="store_true",
                       help="у записі напевно не літав жоден дрон: кожна тривога хибна (хибні тривоги на годину без еталону)")
    src = r.add_mutually_exclusive_group(required=True)
    src.add_argument("--config", help="YAML-конфіг сервісу: датчики, параметри трекінгу, scan_dt")
    src.add_argument("--sim-sensors", choices=["ideal", "realistic"], help="датчики симулятора (для записів із `simulate`)")
    r.add_argument("--scan-dt", type=float, default=0.0, help="крок скану, с (за замовчуванням із конфігу, інакше 0.5)")
    r.add_argument("--cutoff", type=float, default=100.0, help="OSPA: c, м")
    r.add_argument("-p", type=float, default=2.0, help="OSPA: p")
    r.add_argument("--gate", type=float, default=60.0, help="трек привʼязаний до цілі, якщо ближче, м")
    r.add_argument("--dim", type=int, choices=[2, 3], default=2, help="2: лише горизонталь; 3: з висотою")
    r.add_argument("--truth-offset", type=float, default=0.0, help="зсув годинника еталону відносно датчиків, с (додається до t еталону)")
    r.add_argument("--max-gap", type=float, default=5.0, help="розрив в еталоні довший за це, с: ціль на цей час не активна")
    r.add_argument("--synthetic-heartbeat", action="store_true",
                   help="запис без heartbeat: слати його за кожен датчик із запису на кожен скан "
                        "(інакше датчик, що мовчить понад 5 с, вважається втраченим)")
    r.add_argument("--json", help="зберегти звіт у JSON")
    r.set_defaults(fn=_cmd_run)
    s = sub.add_parser("simulate", help="згенерувати запис із симулятора (еталон відомий)")
    s.add_argument("--out", required=True, help="тека для events.jsonl і truth.jsonl")
    s.add_argument("--scenario", choices=["swarm", "base", "maneuver", "ring", "none"], default="swarm",
                   help="maneuver: швидкості моделей, повороти, зависання; ring: заходи дронів із кільцевим крилом на об'єкт "
                        "(останній удар на ~180 с: задайте --duration 200); none: без дронів (хибні відмітки й птахи)")
    s.add_argument("--birds", type=float, default=0.0, help="груп птахів на годину (припущення: порахуйте на своєму місці)")
    s.add_argument("--realistic", action="store_true", help="датчики з bias і затримками")
    s.add_argument("--duration", type=float, default=110.0)
    s.add_argument("--scan-dt", type=float, default=0.5)
    s.add_argument("--seed", type=int, default=1)
    s.set_defaults(fn=_cmd_simulate)
    return ap


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):   # Windows: у каналі кодування за замовчуванням не вміє українську (у тестах потік підмінено)
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    a = build_parser().parse_args(argv)
    try:
        return int(a.fn(a))
    except EvalError as e:
        print(f"помилка: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
