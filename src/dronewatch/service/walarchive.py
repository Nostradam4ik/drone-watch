"""Безперервний архів WAL на машині копій: закриті сегменти шифруються age, пропуски й підміна видно в перевірці.

pg_receivewal пише сегменти в tmpfs; ship_closed шифрує кожен закритий сегмент (і файли .history) у
<архів>/<ЧАСОВА ЛІНІЯ>/<імʼя>.age (усередині gzip) з описом .age.json (sha256, розмір), атомарно,
і видаляє відкритий текст. Приватного ключа тут немає.
Сегмент WAL вважається 16 МБ (типове значення initdb і Patroni): імена сегментів рахуються з цього."""
import gzip
import json
import re
import shutil
import time
from itertools import pairwise
from pathlib import Path
from typing import Any

from dronewatch.service.backup import BackupError, _tool, sha256_of

SEGMENT = re.compile(r"[0-9A-F]{24}")
HISTORY = re.compile(r"[0-9A-F]{8}\.history")
SEG_PER_LOG = 256   # сегментів по 16 МБ у «логічному файлі» WAL (4 ГБ)


def timeline_of(name: str) -> str:
    return name[:8]


def number_of(name: str) -> int:
    """Наскрізний номер сегмента на часовій лінії."""
    return int(name[8:16], 16) * SEG_PER_LOG + int(name[16:24], 16)


def segment_name(timeline: str, number: int) -> str:
    return f"{timeline}{number // SEG_PER_LOG:08X}{number % SEG_PER_LOG:08X}"


def archived(out_dir: Path) -> set[str]:
    """Імена вже збережених файлів (без .age): лише ті, що мають опис, тобто дописані до кінця."""
    return {p.name[:-len(".age.json")] for p in out_dir.glob("*/*.age.json")}


def _later_timeline_covers(name: str, known: set[str]) -> bool:
    """Чи є сегмент ПІЗНІШОЇ часової лінії з тим самим номером: тоді відкритий (.partial) сегмент цієї лінії вже не допишеться."""
    stem = name[:-len(".partial")]
    n, tl = number_of(stem), timeline_of(stem)
    return any(SEGMENT.fullmatch(k) and timeline_of(k) > tl and number_of(k) == n for k in
               (x[:-len(".partial")] if x.endswith(".partial") else x for x in known))


def _encrypt(plain: Path, out_dir: Path, name: str, recipient: str) -> None:
    folder = out_dir / timeline_of(name)
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / (name + ".age")
    tmp = folder / f".{name}.age.tmp"
    packed = plain.with_name(f".{name}.gz")   # поруч із відкритим текстом, тобто теж лише в tmpfs
    try:
        # age не стискає, а сегмент, закритий за archive_timeout, майже весь із нулів
        with plain.open("rb") as src, gzip.open(packed, "wb", compresslevel=1) as dst:
            shutil.copyfileobj(src, dst)
        _tool(["age", "--encrypt", "--recipient", recipient, f"--output={tmp}", str(packed)])
        tmp.chmod(0o600)
        meta = {"file": dest.name, "created": time.time(), "sha256": sha256_of(tmp), "size": tmp.stat().st_size}
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)
        packed.unlink(missing_ok=True)
    meta_path = folder / (name + ".age.json")
    meta_tmp = folder / f".{name}.json.tmp"
    meta_tmp.write_text(json.dumps(meta), encoding="utf-8")
    meta_tmp.replace(meta_path)


def ship_closed(in_dir: Path, out_dir: Path, recipient: str) -> list[str]:
    """Шифрує закриті сегменти й .history з in_dir в out_dir, видаляє відкритий текст. Повертає імена, збережені цього разу.
    Відкритий (.partial) сегмент лишається, доки не зʼявиться сегмент пізнішої часової лінії з тим самим номером (перемикання):
    тоді його вже ніхто не допише, і він потрібен для відновлення до моменту перемикання."""
    out_dir.mkdir(parents=True, exist_ok=True)
    present = {p.name for p in in_dir.iterdir() if p.is_file()}
    known = present | archived(out_dir)
    shipped: list[str] = []
    for name in sorted(present):
        closed = SEGMENT.fullmatch(name) or HISTORY.fullmatch(name)
        partial = name.endswith(".partial") and SEGMENT.fullmatch(name[:-len(".partial")])
        if not (closed or partial):
            continue
        if partial and not _later_timeline_covers(name, known):
            continue
        if name not in archived(out_dir):
            _encrypt(in_dir / name, out_dir, name, recipient)
            shipped.append(name)
        (in_dir / name).unlink(missing_ok=True)
    return shipped


def wal_status(out_dir: Path, max_age_s: float, now: float | None = None) -> dict[str, Any]:
    """Для моніторингу: архів є, свіжий, без пропусків у ряді сегментів, файли цілі. BackupError з поясненням, якщо ні.
    Хеш звіряється лише в найновішого файлу (інакше кожна перевірка читала б увесь архів); у решти звіряється розмір."""
    items: list[tuple[str, dict[str, Any]]] = []
    for meta_path in sorted(out_dir.glob("*/*.age.json")):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta["created"], meta["size"], meta["sha256"] = float(meta["created"]), int(meta["size"]), str(meta["sha256"])
        except (OSError, ValueError, KeyError, TypeError) as e:
            raise BackupError(f"пошкоджений опис файлу архіву WAL {meta_path.name}") from e
        items.append((meta_path.name[:-len(".age.json")], meta))
    segments = [(n, m) for n, m in items if SEGMENT.fullmatch(n.removesuffix(".partial"))]
    if not segments:
        raise BackupError("архіву WAL немає")
    for name, meta in items:
        path = out_dir / timeline_of(name) / (name + ".age")
        if not path.is_file() or path.stat().st_size != meta["size"]:
            raise BackupError(f"файл архіву WAL {name} відсутній або пошкоджений (розмір)")
    newest = max(segments, key=lambda it: (timeline_of(it[0]), number_of(it[0].removesuffix(".partial"))))
    newest_path = out_dir / timeline_of(newest[0]) / (newest[0] + ".age")
    if sha256_of(newest_path) != newest[1]["sha256"]:
        raise BackupError(f"файл архіву WAL {newest[0]} пошкоджений (хеш не збігається)")
    by_timeline: dict[str, list[int]] = {}
    for n, _ in segments:
        by_timeline.setdefault(timeline_of(n), []).append(number_of(n.removesuffix(".partial")))
    for tl, numbers in sorted(by_timeline.items()):
        numbers.sort()
        for a, b in pairwise(numbers):
            if b - a > 1:
                raise BackupError(f"у архіві WAL пропуск: немає сегмента {segment_name(tl, a + 1)} (до {segment_name(tl, b - 1)})")
        if tl != "00000001" and not any(n == f"{tl}.history" for n, _ in items):
            raise BackupError(f"немає файлу історії {tl}.history: без нього відновлення через перемикання неможливе")
    age = (time.time() if now is None else now) - max(m["created"] for _, m in segments)
    if age > max_age_s:
        raise BackupError(f"архів WAL застарів: останній сегмент {age:.0f} с тому, межа {max_age_s:g} с")
    return {"newest": newest[0], "age_s": age, "segments": len(segments), "gaps": []}
