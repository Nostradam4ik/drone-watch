"""Read the pinned CMU and soaring bird releases offline. Never extract archive paths."""
from __future__ import annotations

import csv
import hashlib
import io
import itertools
import random
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from zipfile import ZipFile

import numpy as np
import yaml
from numpy.typing import NDArray

from dronewatch.geo import LocalFrame

Points = NDArray[np.float64]


@dataclass
class Sample:
    species: str
    cluster: str
    speed: str
    wp: Points
    speed_ratio: float | None = None


def segments(wp: Points, *, bird: bool) -> Iterator[Points]:
    """Invalid samples are barriers. Keep source order, including pauses within a flight."""
    if len(wp) < 2:
        return
    dt, dx, dy, dz = np.diff(wp, axis=0).T
    valid = np.asarray(np.isfinite(wp).all(axis=1))
    links = (valid[:-1] & valid[1:] & (dt > 0) & (dt <= 2)
             & (np.hypot(dx, dy) <= 60 * dt) & (abs(dz) <= 30 * dt))
    starts = np.flatnonzero(links & ~np.r_[False, links[:-1]])
    ends = np.flatnonzero(links & ~np.r_[links[1:], False]) + 1
    for i, j in zip(starts, ends, strict=True):
        if wp[j, 0] - wp[i, 0] < 20 or np.median(dt[i:j]) > 1.000001:
            continue
        part = wp[i:j + 1]
        if np.ptp(part[:, 1:3], axis=0).max() < 20 or speed(part) < (3 if bird else 1):
            continue
        yield part - part[0]


def speed(wp: Points) -> float:
    dt, dx, dy, _ = np.diff(wp, axis=0).T
    return float(np.median(np.hypot(dx, dy) / dt))


def rows(archive: ZipFile, name: str) -> Iterator[dict[str, str]]:
    # Files are hash-checked before opening. Only stream named members, never extract.
    info = archive.getinfo(name)
    if info.file_size > 300_000_000 or info.flag_bits & 1:
        raise ValueError("Unexpected CSV member")
    with archive.open(info) as raw, io.TextIOWrapper(raw, encoding="utf-8-sig", newline="") as stream:
        yield from csv.DictReader(stream)


def drones(folder: Path) -> list[Sample]:
    samples = []
    with ZipFile(folder / "flights.zip") as archive, (folder / "parameters.csv").open(encoding="utf-8-sig", newline="") as params:
        for meta in csv.DictReader(params):
            if meta["route"] not in {f"R{i}" for i in range(1, 8)}:
                continue
            data = rows(archive, f"flights/{int(meta['flight'])}.csv")
            t, lon, lat, z = np.array([[float(r[k]) for k in ("time", "position_x", "position_y", "position_z")] for r in data]).T
            x, y = LocalFrame((lat[0], lon[0])).to_xy(lon, lat)
            parts = segments(np.column_stack((t, x, y, z)), bird=False)
            wp = max(parts, key=lambda a: a[-1, 0], default=None)
            if wp is not None:
                cluster = "/".join(meta[key] for key in ("route", "speed", "payload", "altitude"))
                # Diagnostic on the whole qualifying path, never a selection criterion.
                setpoint = float(meta["speed"])
                dt, dx, dy, _ = np.diff(wp, axis=0).T
                ratio = float(np.percentile(np.hypot(dx, dy) / dt, 75)) / setpoint
                samples.append(Sample("M100", cluster, "cruise<=4" if setpoint <= 4 else "cruise>4", wp, ratio))
    return samples


def _bird_row(row: dict[str, str]) -> list[float]:
    if any(row.get(k, "False") != "False" for k in ("to_impute", "to_discard")):
        return [np.nan] * 4
    # Use Y east, X north. For Geronticus this is a convention, as geographic fields are unreliable.
    return [float(row[k] or "nan") for k in ("date_in_unix", "CoordinatesY(m)", "CoordinatesX(m)", "ele")]


def birds(folder: Path, members: list[str]) -> list[Sample]:
    choices: dict[tuple[str, str], list[Points]] = defaultdict(list)
    with ZipFile(folder / "dataset.zip") as archive:
        for name in sorted(members):
            species = Path(name).stem.split("_Dataset")[0]
            for (identity, _, _flight), group in itertools.groupby(rows(archive, name), key=_bird_key):
                if identity:
                    parts = segments(np.array([_bird_row(row) for row in group]), bird=True)
                    for part in parts:
                        choices[species, identity].append(part)
    rng = random.Random(20261222)
    samples = []
    for (species, identity), options in sorted(choices.items()):
        wp = rng.choice(options)
        cluster = species if species == "Geronticus_eremita" else f"{species}/{identity}"
        samples.append(Sample(species, cluster, "median<10" if speed(wp) < 10 else "median>=10", wp))
    return samples


def _bird_key(row: dict[str, str]) -> tuple[str, str, str]:
    return row["individuals"].strip(), row["only_date"], row.get("flight_no", "")


def load(folder: Path) -> tuple[list[Sample], list[Sample]]:
    manifest = yaml.safe_load(Path(__file__).with_name("trajectories.yaml").read_text(encoding="utf-8"))
    for name, entry in manifest["files"].items():
        with (folder / name).open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != entry["sha256"]:
                raise ValueError(f"Wrong SHA-256 for {name}")
    return drones(folder), birds(folder, manifest["birds"])
