#!/usr/bin/env python3
"""Калібрування датчиків за еталонним польотом свого дрона з GNSS (fusion.registration).

    dronewatch-gps2truth --csv flight.csv --config deploy/config.yaml --alt-col alt --alt-offset 130 --out gps.jsonl
    dronewatch-calibrate --events flight.jsonl --truth gps.jsonl --config deploy/config.yaml --json calibration.json

Події такі самі, як для `dronewatch-eval` (сирі, без поправок: bias із конфігу тут не віднімається, поправки видаються
повні). Конфіг НЕ змінюється: команда лише радить, а переносить людина. Щоб параметри не маскувалися один під одний,
літайте колами РІЗНОГО радіуса, в ОБИДВА боки, на двох висотах, і не лише навколо самого датчика.
Годинник GNSS і датчиків має бути спільний (NTP/GPS): однаковий зсув у всіх датчиків означає, що зсунутий еталон."""
import argparse
import json
import sys
from pathlib import Path
from typing import Any

import numpy as np

from dronewatch.fusion.models import SOUND_SPEED
from dronewatch.fusion.registration import GPS_M, RADAR_FIELDS, Path3D, Registration, register
from dronewatch.service import config
from dronewatch.service.evaluate import EvalError, _jsonl, _num, read_events

LABELS = {"east_m": "позиція на схід, м", "north_m": "позиція на північ, м", "range_bias_m": "дальність, м",
          "azimuth_bias_deg": "азимут, °", "elevation_bias_deg": "кут місця, °", "clock_s": "годинник, с"}


def read_path(path: Path, target_id: str | None, max_gap_s: float) -> Path3D:
    rows: dict[str, list[tuple[float, float, float, float]]] = {}
    for n, r in _jsonl(path):
        where = f"{path}:{n}"
        if not isinstance(r.get("id"), str):
            raise EvalError(f"{where}: потрібне рядкове поле 'id'")
        rows.setdefault(r["id"], []).append((_num(r, "t", where), _num(r, "x", where), _num(r, "y", where),
                                             _num(r, "z", where, default=0.0)))
    if target_id is None and len(rows) == 1:
        target_id = next(iter(rows))
    if target_id not in rows:
        raise EvalError(f"{path}: вкажіть --id еталонного дрона; у файлі є {sorted(rows) or 'порожньо'}")
    if len(rows[target_id]) < 2:
        raise EvalError(f"{path}: в еталоні менше двох точок")
    return Path3D(rows[target_id], max_gap_s)


def measurements(events: list[dict[str, Any]], sensor_id: str, fields: tuple[str, ...]) -> tuple[np.ndarray, np.ndarray]:
    ts, z = [], []
    for e in events:
        if e["sensor_id"] != sensor_id or e.get("heartbeat"):
            continue
        row = [e.get(f) for f in fields]
        if all(isinstance(v, int | float) and not isinstance(v, bool) and np.isfinite(v) for v in row):
            ts.append(e["ts"])
            z.append(row)
    return np.array(ts, float), np.array(z, float).reshape(len(ts), len(fields))


def suggestion(sc: config.SensorCfg, r: Registration) -> dict[str, Any]:
    """Що вписати в конфіг: лише визначені поправки, решта лишається як у конфігу."""
    out: dict[str, Any] = {}
    if r.determined["east_m"] and r.determined["north_m"]:
        out["position"] = [round(sc.position[0] + r.value["east_m"], 1), round(sc.position[1] + r.value["north_m"], 1),
                           *sc.position[2:]]
    bias = sc.bias.model_dump()
    for key, name in (("range_m", "range_bias_m"), ("azimuth_deg", "azimuth_bias_deg"), ("elevation_deg", "elevation_bias_deg")):
        if r.determined.get(name):
            bias[key] = round(r.value[name], 2)
    if bias != sc.bias.model_dump():
        out["bias"] = bias
    if r.determined["clock_s"] and sc.latency_s + r.value["clock_s"] >= 0:
        out["latency_s"] = round(sc.latency_s + r.value["clock_s"], 2)
    return out


def calibrate(cfg: config.Config, events: list[dict[str, Any]], path: Path3D, gps_m: float = GPS_M) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for sc in cfg.sensors:
        radar = sc.type == "radar"
        fields = RADAR_FIELDS if radar else ("azimuth_deg",)
        ts, z = measurements(events, sc.id, fields)
        sigma = (sc.noise.range_m, sc.noise.azimuth_deg, sc.noise.elevation_deg) if radar else (sc.noise.azimuth_deg,)
        try:
            r = register("radar" if radar else "bearing", sc.position, ts, z, path, sigma=sigma, latency_s=sc.latency_s,
                         prop_speed=SOUND_SPEED if sc.type == "acoustic" else 0.0, gps_m=gps_m)
        except ValueError as e:
            out[sc.id] = {"error": str(e)}
            continue
        out[sc.id] = {"used": r.used, "total": r.total, "value": r.value, "std": r.std, "determined": r.determined,
                      "rms_before": r.rms_before, "rms_after": r.rms_after, "latency_s": sc.latency_s,
                      "suggested": suggestion(sc, r)}
    return out


def format_report(report: dict[str, dict[str, Any]]) -> str:
    lines: list[str] = []
    for sid, r in report.items():
        if "error" in r:
            lines += [f"{sid}: не відкалібровано: {r['error']}", ""]
            continue
        lines.append(f"{sid}: вимірювань за еталоном {r['used']} з {r['total']}")
        for name, v in r["value"].items():
            mark = "" if r["determined"][name] else "   НЕ ВИЗНАЧЕНО цим польотом"
            lines.append(f"  {LABELS[name]:<22}{v:+8.2f}  ± {r['std'][name]:.2f}{mark}")
        lines.append("  нев'язки (СКВ) без поправок → з ними: " + ", ".join(
            f"{k} {r['rms_before'][k]:.2f} → {r['rms_after'][k]:.2f}" for k in r["rms_after"]))
        if r["determined"]["clock_s"] and r["latency_s"] + r["value"]["clock_s"] < 0:
            lines.append("  годинник датчика СПІШИТЬ: від'ємної latency_s не буває, виправте синхронізацію часу (NTP)")
        if r["suggested"]:
            lines.append("  у конфіг: " + json.dumps(r["suggested"], ensure_ascii=False))
        if not all(r["determined"].values()):
            lines.append("  не все визначено: літайте колами різного радіуса, в обидва боки, на двох висотах")
        lines.append("")
    lines.append("Конфіг не змінено. Перевірте поправки (другий політ, рулетка) і перенесіть самі.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):   # Windows: канал за замовчуванням не вміє українську
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(prog="dronewatch-calibrate", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--events", required=True, help="JSONL із подіями датчиків за час польоту")
    ap.add_argument("--truth", required=True, help="JSONL еталону (dronewatch-gps2truth)")
    ap.add_argument("--config", required=True, help="YAML-конфіг сервісу")
    ap.add_argument("--id", help="імʼя еталонного дрона, якщо в еталоні їх кілька")
    ap.add_argument("--gps-error", type=float, default=GPS_M, help="сталий зсув GNSS еталону, м, 1σ (з RTK близько 0)")
    ap.add_argument("--max-gap", type=float, default=5.0, help="розрив в еталоні довший за це, с: на цей час еталону немає")
    ap.add_argument("--json", help="зберегти звіт у JSON")
    a = ap.parse_args(argv)
    try:
        cfg = config.load(a.config)
        report = calibrate(cfg, read_events(Path(a.events)), read_path(Path(a.truth), a.id, a.max_gap), a.gps_error)
    except EvalError as e:
        print(f"помилка: {e}", file=sys.stderr)
        return 2
    print(format_report(report))
    if a.json:
        Path(a.json).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if any("error" not in r for r in report.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
