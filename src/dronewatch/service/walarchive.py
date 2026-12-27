"""Безперервний архів WAL на машині копій: закриті сегменти шифруються age, пропуски й підміна видно в перевірці.

pg_receivewal пише сегменти в tmpfs; ship_closed шифрує кожен закритий сегмент (і файли .history) у
<архів>/<ЧАСОВА ЛІНІЯ>/<імʼя>.age (усередині gzip) з описом .age.json (sha256, розмір), атомарно,
скидає це на диск і лише тоді видаляє відкритий текст. Приватного ключа тут немає.
Сегмент WAL вважається 16 МБ (типове значення initdb і Patroni): імена сегментів рахуються з цього."""
import gzip
import json
import os
import re
import shutil
import time
from itertools import pairwise
from pathlib import Path
from typing import Any

from dronewatch.service.backup import BackupError, _tool, sha256_of

SEGMENT = re.compile(r"[0-9A-F]{24}")
HISTORY = re.compile(r"[0-9A-F]{8}\.history")
LSN = re.compile(r"([0-9A-F]{1,8})/([0-9A-F]{1,8})")
SEGMENT_BYTES = 16 * 1024 * 1024
SEG_PER_LOG = 256   # сегментів по 16 МБ у «логічному файлі» WAL (4 ГБ)


def timeline_of(name: str) -> str:
    return name[:8]


def number_of(name: str) -> int:
    """Наскрізний номер сегмента на часовій лінії."""
    return int(name[8:16], 16) * SEG_PER_LOG + int(name[16:24], 16)


def segment_name(timeline: str, number: int) -> str:
    return f"{timeline}{number // SEG_PER_LOG:08X}{number % SEG_PER_LOG:08X}"


def switch_lsn_of(history: Path) -> str | None:
    """Де лінія відгалузилась: LSN з останнього рядка файлу .history. None, якщо файл нерозбірливий."""
    lines = [ln.split() for ln in history.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip() and ln.strip()[0] != "#"]
    return lines[-1][1] if lines and len(lines[-1]) > 1 and LSN.fullmatch(lines[-1][1]) else None


def _switch_segment(lsn: Any) -> int:
    """Номер сегмента, з якого починається нова лінія. ValueError, якщо це не LSN."""
    m = LSN.fullmatch(lsn) if isinstance(lsn, str) else None
    if not m:
        raise ValueError("switch_lsn")
    return ((int(m[1], 16) << 32) | int(m[2], 16)) // SEGMENT_BYTES


def archived(out_dir: Path) -> set[str]:
    """Імена вже збережених файлів (без .age): лише ті, що мають опис, тобто дописані до кінця."""
    return {p.name[:-len(".age.json")] for p in out_dir.glob("*/*.age.json")}


def _later_timeline_covers(name: str, known: set[str]) -> bool:
    """Чи є сегмент ПІЗНІШОЇ часової лінії з тим самим номером: тоді відкритий (.partial) сегмент цієї лінії вже не допишеться."""
    stem = name[:-len(".partial")]
    n, tl = number_of(stem), timeline_of(stem)
    return any(SEGMENT.fullmatch(k) and timeline_of(k) > tl and number_of(k) == n for k in
               (x[:-len(".partial")] if x.endswith(".partial") else x for x in known))


def _fsync(path: Path, flags: int = os.O_RDWR) -> None:
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(path: Path) -> None:
    if os.name != "nt":   # Windows каталог так не відкриває; приймач працює лише в Linux-контейнері
        _fsync(path, os.O_RDONLY)


def _encrypt(plain: Path, out_dir: Path, name: str, recipient: str) -> None:
    folder = out_dir / timeline_of(name)
    if not folder.is_dir():
        folder.mkdir(parents=True, exist_ok=True)
        _fsync_dir(out_dir)
    dest = folder / (name + ".age")
    tmp = folder / f".{name}.age.tmp"
    packed = plain.with_name(f".{name}.gz")   # поруч із відкритим текстом, тобто теж лише в tmpfs
    try:
        # age не стискає, а сегмент, закритий за archive_timeout, майже весь із нулів
        with plain.open("rb") as src, gzip.open(packed, "wb", compresslevel=1) as dst:
            shutil.copyfileobj(src, dst)
        _tool(["age", "--encrypt", "--recipient", recipient, f"--output={tmp}", str(packed)])
        tmp.chmod(0o600)
        meta = {"file": dest.name, "created": time.time(), "sha256": sha256_of(tmp), "size": tmp.stat().st_size,
                "plain_sha256": sha256_of(plain)}
        if HISTORY.fullmatch(name) and (switch := switch_lsn_of(plain)):
            meta["switch_lsn"] = switch   # перевірка не має ключа й сам файл історії прочитати не зможе
        _fsync(tmp)
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)
        packed.unlink(missing_ok=True)
    meta_path = folder / (name + ".age.json")
    meta_tmp = folder / f".{name}.json.tmp"
    meta_tmp.write_text(json.dumps(meta), encoding="utf-8")
    _fsync(meta_tmp)
    meta_tmp.replace(meta_path)
    _fsync_dir(folder)   # відкритий текст видаляється одразу після цього, а сервер той WAL уже міг прибрати


def _same_content(plain: Path, out_dir: Path, name: str) -> bool:
    meta_path = out_dir / timeline_of(name) / (name + ".age.json")
    try:
        return bool(json.loads(meta_path.read_text(encoding="utf-8"))["plain_sha256"] == sha256_of(plain))
    except (ValueError, KeyError, TypeError):
        return False


def ship_closed(in_dir: Path, out_dir: Path, recipient: str) -> list[str]:
    """Шифрує закриті сегменти й .history з in_dir в out_dir, видаляє відкритий текст. Повертає імена, збережені цього разу.
    Відкритий (.partial) сегмент лишається, доки не зʼявиться сегмент пізнішої часової лінії з тим самим номером (перемикання):
    тоді його вже ніхто не допише, і він потрібен для відновлення до моменту перемикання.
    Те саме імʼя з ІНШИМ вмістом (кластер переініціалізовано, а архів лишився) не стирається: решта зберігається, далі BackupError."""
    out_dir.mkdir(parents=True, exist_ok=True)
    present = {p.name for p in in_dir.iterdir() if p.is_file()}
    known = present | archived(out_dir)
    shipped: list[str] = []
    clashes: list[str] = []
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
        elif not _same_content(in_dir / name, out_dir, name):
            clashes.append(name)
            continue
        (in_dir / name).unlink(missing_ok=True)
    if clashes:
        raise BackupError(f"в архіві вже є {clashes[0]} з іншим вмістом (усього таких {len(clashes)}): "
                          "схоже на інший кластер у тому самому каталозі. Нічого не стерто; перенесіть старий архів wal/ і base/ вбік")
    return shipped


def wal_status(out_dir: Path, max_age_s: float, now: float | None = None, since: int = 0) -> dict[str, Any]:
    """Для моніторингу: архів є, свіжий, без пропусків у ряді сегментів, файли цілі. BackupError з поясненням, якщо ні.
    Хеш звіряється лише в найновішого файлу (інакше кожна перевірка читала б увесь архів); у решти звіряється розмір.
    since: номер першого сегмента найновішої доброї базової копії. Пропуск, що закінчився раніше, вже не заважає відновленню
    з неї: він не збій, а лише перелічується в "gaps"."""
    items: list[tuple[str, dict[str, Any]]] = []
    switches: dict[str, int] = {}   # часова лінія -> сегмент, з якого вона починається (в архівах до цієї зміни невідомий)
    for meta_path in sorted(out_dir.glob("*/*.age.json")):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta["created"], meta["size"], meta["sha256"] = float(meta["created"]), int(meta["size"]), str(meta["sha256"])
            if "switch_lsn" in meta:
                switches[timeline_of(meta_path.name)] = _switch_segment(meta["switch_lsn"])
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
    gaps: list[tuple[str, str]] = []
    oldest = min((n for numbers in by_timeline.values() for n in numbers), default=0)
    previous: int | None = None   # останній сегмент попередньої часової лінії
    for tl, numbers in sorted(by_timeline.items()):
        numbers.sort()
        # нова лінія починається із сегмента, на якому перемкнулись, тобто не пізніше наступного після кінця старої. Старий лідер
        # міг писати й після точки перемикання: ті його сегменти нової лінії не замінюють. Стерте очищенням (раніше за найстаріший
        # сегмент архіву) пропуском не є
        if previous is not None and tl in switches:
            previous = min(previous, max(switches[tl], oldest) - 1)
        for a, b in pairwise(numbers if previous is None else [previous, *numbers]):
            if b - a > 1:
                first, last = segment_name(tl, a + 1), segment_name(tl, b - 1)
                if b > since:
                    raise BackupError(f"у архіві WAL пропуск: немає сегмента {first} (до {last})")
                gaps.append((first, last))
        previous = numbers[-1]
        if tl != "00000001" and not any(n == f"{tl}.history" for n, _ in items):
            raise BackupError(f"немає файлу історії {tl}.history: без нього відновлення через перемикання неможливе")
    age = (time.time() if now is None else now) - max(m["created"] for _, m in segments)
    if age > max_age_s:
        raise BackupError(f"архів WAL застарів: останній сегмент {age:.0f} с тому, межа {max_age_s:g} с")
    return {"newest": newest[0], "age_s": age, "segments": len(segments), "gaps": gaps}
