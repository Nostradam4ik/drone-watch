"""Paired one-target experiments. Transform paths rigidly and crop in time, never rescale."""
from __future__ import annotations

import argparse
import json
from collections import Counter
from collections.abc import Iterable
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np

from dronewatch.fusion.metrics import Scorer, TruthSet
from dronewatch.fusion.motion import maneuver_targets
from dronewatch.fusion.sim import BIRD, Target, bird_targets, default_sensors, swarm_targets
from dronewatch.service import evaluate
from dronewatch.service.real_tracks import Points, Sample, load

SEEDS = (11, 23, 37, 53)
# Freeze the first bird stream used by the original 26-flight run, independent of cohort size.
BIRD_STREAM_START = 26


def window(wp: Points, start: float, end: float) -> Points:
    t = wp[:, 0]
    if not t[0] <= start < end <= t[-1]:
        raise ValueError("Window outside the recording")
    times = np.r_[start, t[(t > start) & (t < end)], end]
    return np.column_stack([times - start, *(np.interp(times, t, col) for col in wp[:, 1:].T)])


def crossing(wp: Points, radius: float) -> Points | None:
    """First continuous interval inside the disk, including interpolated endpoints."""
    xy = wp[:, 1:3]
    inside = np.flatnonzero(np.linalg.norm(xy, axis=1) <= radius + 1e-8)
    if not len(inside):
        return None
    i = inside[0]
    j = i + np.argmax(np.r_[np.diff(inside) > 1, True])

    def edge(inner: int, outer: int) -> float:
        p = xy[inner]
        d = xy[outer] - p
        a, b, c = d @ d, p @ d, p @ p - radius**2
        u = np.clip((-b + np.sqrt(max(0, b*b - a*c))) / a, 0, 1)
        return float(wp[inner, 0] + u * (wp[outer, 0] - wp[inner, 0]))

    start = edge(i, i-1) if i else wp[0, 0]
    end = edge(j, j+1) if j+1 < len(wp) else wp[j, 0]
    return window(wp, start, end) if end > start else None


def direction(angle: float) -> Points:
    return np.array([np.cos(angle), np.sin(angle)])


def enter(wp: Points, radius: float, rng: np.random.Generator) -> Points | None:
    # Same entry ray as sim._bird_transit. Begin at its intersection with radar reach.
    origin = 1.05 * radius * direction(rng.uniform(-np.pi, np.pi))
    aim = .7 * radius * np.sqrt(rng.random()) * direction(rng.uniform(-np.pi, np.pi))
    ray = aim - origin
    ray /= np.linalg.norm(ray)
    b = origin @ ray
    start = origin + (-b - np.sqrt(b*b - origin @ origin + radius**2)) * ray
    first = rng.integers(np.searchsorted(wp[:, 0], wp[-1, 0] - 20, side="right"))
    part = wp[first:] - wp[first]
    offset = part[:, 1:3]
    moving = np.flatnonzero(np.linalg.norm(offset, axis=1) > 0)
    if not len(moving):
        return None
    delta = np.arctan2(*ray[::-1]) - np.arctan2(*offset[moving[0], ::-1])
    c, s = direction(delta)
    part[:, 1:3] = offset @ [[c, s], [-s, c]] + start
    return crossing(part, radius)


def closest_height(wp: Points) -> float:
    p = wp[:-1, 1:3]
    d = np.diff(wp[:, 1:3], axis=0)
    norm = (d*d).sum(axis=1)
    u = np.clip(np.divide(-(p*d).sum(axis=1), norm, out=np.zeros_like(norm), where=norm > 0), 0, 1)
    k = np.argmin(np.linalg.norm(p + d*u[:, None], axis=1))
    return float(wp[k, 3] + u[k] * (wp[k+1, 3] - wp[k, 3]))


class NoCrossing(ValueError):
    """A selected path cannot supply a full pair under the placement rules."""


def bird_pair(wp: Points, rng: np.random.Generator, rejected: Counter[str]) -> dict[str, Target]:
    radius = evaluate.reach_m(default_sensors(True), "radar")
    for _ in range(500):
        flock = bird_targets(120, 60, radius, int(rng.integers(2**31)))
        if not flock:
            rejected["empty"] += 1
            continue
        model = crossing(flock[0].wp, radius)
        actual = enter(wp, radius, rng)
        if model is None or actual is None or min(model[-1, 0], actual[-1, 0]) < 20:
            rejected["short"] += 1
            continue
        end = np.floor(2 * min(120, model[-1, 0], actual[-1, 0])) / 2
        actual = window(actual, 0, end)
        actual[:, 3] += rng.uniform(*BIRD["alt_m"]) - closest_height(actual)
        if actual[:, 3].min() < 0:
            rejected["underground"] += 1
            continue
        return {key: Target("bird", path, kind="bird", rel=flock[0].rel)
                for key, path in (("recorded", actual), ("bird_targets", window(model, 0, end)))}
    raise NoCrossing("No valid crossing after 500 attempts")


def drone_triple(wp: Points, rng: np.random.Generator) -> dict[str, Target]:
    seed = int(rng.integers(2**31))
    paths = {"recorded": wp, "swarm": swarm_targets(1, seed)[0].wp, "maneuver": maneuver_targets(1, seed)[0].wp}
    duration = np.floor(2 * min(60, *(p[-1, 0] - p[0, 0] for p in paths.values()))) / 2
    anchor = 300 * np.sqrt(rng.random()) * direction(rng.uniform(-np.pi, np.pi))
    targets = {}
    for key, path in paths.items():
        start = (path[-1, 0] + path[0, 0] - duration) / 2
        part = window(path, start, start + duration)
        part[:, 3] += 25 - part[:, 3].min()
        target = Target("drone", part)
        target.wp[:, 1:3] += anchor - target.pos(duration / 2)[:2]
        targets[key] = target
    return targets

class SingleScorer(Scorer):
    """Count losses of the sole target using the scorer's existing assignment."""
    matched = False
    breaks = 0

    def step(self, t: float, tracks: dict[int, np.ndarray], truth: dict[str, np.ndarray], *,
             alarms: Iterable[int] = (), truth_present: bool = True) -> None:
        before = len(self._errs)
        super().step(t, tracks, truth, alarms=alarms, truth_present=truth_present)
        found = len(self._errs) > before
        if truth and self.matched and not found:
            self.breaks += 1
        self.matched = found


def measure(target: Target, seed: int) -> dict[str, float]:
    duration = float(target.wp[-1, 0])
    events, rows, sensors = evaluate.simulate_recording(targets=[target], realistic=True, duration=duration, seed=seed)
    kinds: dict[str, str] = {target.name: target.kind}
    truth = TruthSet([(r["t"], r["id"], r["x"], r["y"], r["z"]) for r in rows], kinds=kinds)
    clock = evaluate._Clock(events[0]["ts"])
    engine = evaluate.engine_for(sensors, clock, scan_dt=.5)
    scorer = SingleScorer(kinds=kinds)
    try:
        result = evaluate.replay(engine, clock, events, truth, scorer, scan_dt=.5)
    finally:
        engine.close()
    if target.kind == "bird":
        return {"alarmed": result["other_alarmed"].get("bird", 0), "alarms": result["alarms_by"].get("bird", 0)}
    keys = ("missed_pct", "rmse_m", "ospa_mean", "id_switches", "time_to_confirm_s", "never_found")
    return {**{k: result[k] for k in keys}, "breaks": scorer.breaks}


def run(seed: int, samples: list[Sample]) -> tuple[list[dict[str, dict[str, float]]], Counter[str], list[float]]:
    rejected: Counter[str] = Counter()
    results: list[dict[str, dict[str, float]]] = []
    durations = []
    bird_index = 0
    for i, sample in enumerate(samples):
        if sample.species == "M100":
            # New flights must not reuse a bird stream.
            stream = [seed, i] if i < BIRD_STREAM_START else [seed, i, 1]
        else:
            stream = [seed, BIRD_STREAM_START + bird_index]
            bird_index += 1
        rng = np.random.default_rng(stream)
        try:
            targets = drone_triple(sample.wp, rng) if sample.species == "M100" else bird_pair(sample.wp, rng, rejected)
        except NoCrossing:
            rejected["unplaced_pairs"] += 1
            results.append({})
            durations.append(0.)
            continue
        durations.append(float(targets["recorded"].wp[-1, 0]))
        noise = int(rng.integers(2**31))
        results.append({name: measure(target, noise) for name, target in targets.items()})
    return results, rejected, durations


def average(values: Points, axis: int) -> Points:
    mask = np.isfinite(values)
    count = mask.sum(axis=axis)
    total = np.where(mask, values, 0).sum(axis=axis)
    return np.divide(total, count, out=np.full_like(total, np.nan, dtype=float), where=count > 0)


def estimates(values: Points, clusters: list[str], *, intervals: bool = True) -> list[float | None]:
    """Rows are subjects, columns are seeds. Resample whole clusters, preserving ID weights."""
    means = average(values, 1)
    groups, ids = np.unique(clusters, return_inverse=True)
    valid = np.isfinite(means)
    if not valid.any():
        return [None]
    point = float(means[valid].mean())
    if not intervals or len(np.unique(ids[valid])) < 2:
        return [point]
    rng = np.random.default_rng(20261222)
    draw = rng.integers(len(groups), size=(2000, len(groups)))
    counts = np.bincount(ids[valid], minlength=len(groups))[draw].sum(axis=1)
    sums = np.bincount(ids[valid], weights=means[valid], minlength=len(groups))[draw].sum(axis=1)
    bounds = np.percentile(sums[counts > 0] / counts[counts > 0], [2.5, 97.5])
    return [point, *bounds.tolist()]


def summarize(samples: list[Sample], runs: list[Any], subset: list[int], *, intervals: bool = True) -> dict[str, Any]:
    clusters = [samples[i].cluster for i in subset]
    out: dict[str, Any] = {"subjects": len(subset), "clusters": len(set(clusters))}
    template = runs[0][0][subset[0]]
    for name in template:
        out[name] = {}
        for metric in template[name]:
            values = np.array([[r[0][i][name][metric] for r in runs] for i in subset], dtype=float)
            out[name][metric] = estimates(values, clusters, intervals=intervals)
            if name != "recorded":
                real = np.array([[r[0][i]["recorded"][metric] for r in runs] for i in subset])
                out[name]["recorded_minus_model_" + metric] = estimates(real - values, clusters, intervals=intervals)
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--report-infeasible", action="store_true",
                        help="report IDs missing any paired placement separately and score only complete IDs")
    args = parser.parse_args()
    drones, birds = load(args.folder)
    if len(drones) < 20 or sum(s.wp[-1, 0] for s in drones) < 1800 or not birds:
        raise ValueError("Insufficient motion samples")
    samples = drones + birds
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        runs = list(pool.map(run, SEEDS, [samples] * len(SEEDS)))
    report: dict[str, Any] = {"seeds": SEEDS, "rejected": sum((r[1] for r in runs), Counter())}
    missing = {i for i in range(len(samples)) if any(not r[0][i] for r in runs)}
    report["unplaced_subjects"] = Counter(samples[i].species for i in missing)
    if missing and not args.report_infeasible:
        raise NoCrossing(f"Missing placements for {len(missing)} subjects. Inspect with --report-infeasible.")
    if len(missing) == len(birds):
        raise NoCrossing("No complete bird pairs")
    included = [i for i in range(len(drones), len(samples)) if i not in missing]
    for key, indexes in (("drones", list(range(len(drones)))), ("birds", included)):
        report[key] = summarize(samples, runs, indexes)
        report[key]["paired_seconds"] = sum(r[2][i] for r in runs for i in indexes)
        for label in sorted({samples[i].speed for i in indexes}):
            report[label] = summarize(samples, runs, [i for i in indexes if samples[i].speed == label])
    for species in sorted({samples[i].species for i in included}):
        report[species] = summarize(samples, runs, [i for i in included if samples[i].species == species], intervals=False)
    ratios = [s.speed_ratio for s in drones if s.speed_ratio is not None]
    report["drones"]["median_p75_speed_to_setpoint"] = float(np.median(ratios))
    print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
