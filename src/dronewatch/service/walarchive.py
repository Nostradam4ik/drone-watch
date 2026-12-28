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
from collections.abc import Mapping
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


def is_ancestry(value: Any, timeline: str) -> bool:
    """Чи це родовід лінії: [[предок, LSN перемикання], ...], предки за зростанням і всі раніші за саму лінію."""
    if not isinstance(value, list) or not value:
        return False
    if not all(isinstance(e, list) and len(e) == 2 and type(e[0]) is int for e in value):
        return False
    if not all(isinstance(e[1], str) and LSN.fullmatch(e[1]) for e in value):
        return False
    order = [0, *(e[0] for e in value), int(timeline, 16)]
    return all(x < y for x, y in pairwise(order))


def ancestry_of(history: Path) -> list[list[Any]] | None:
    """Родовід із файлу .history: від кого й на якому LSN відгалузилась кожна лінія. None, якщо файл нерозбірливий."""
    rows = [ln.split() for ln in history.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    found: list[list[Any]] = [[int(r[0]), r[1]] if len(r) > 1 and re.fullmatch(r"[0-9]{1,10}", r[0]) else []
                              for r in rows if r[0][0] != "#"]
    return found if is_ancestry(found, history.name[:8]) else None


def _lsn(lsn: str) -> int:
    high, low = lsn.split("/")
    return (int(high, 16) << 32) | int(low, 16)


def _switch_segment(lsn: str) -> int:
    """Номер сегмента, з якого починається нова лінія."""
    return _lsn(lsn) // SEGMENT_BYTES


def _check_on_path(base: Mapping[str, Any], newest: str, ancestry: list[list[Any]] | None) -> None:
    """Відновлення йде на найновішу лінію. Копія, знята старим лідером уже ПІСЛЯ перемикання (чи на чужому відгалуженні), туди не
    доведе, хоч усі її сегменти в архіві: PostgreSQL відмовить. Без родоводу (архів старішої версії) точка перемикання невідома.
    Стара лінія кінчається ПЕРЕД точкою перемикання: початок і контрольна точка мають бути строго раніше, а кінець копії (межа,
    до якої прочитано) може з нею збігатись. Копії старішої версії цих двох чисел не мають: про них судимо за початком і номером
    останнього сегмента, тож збіг у самому сегменті перемикання може лишитись непоміченим."""
    line = f"{int(base['timeline']):08X}"
    if line == newest:
        return
    if line > newest:
        raise BackupError(f"базова копія {base['label']} знята на лінії {line}, а в архіві WAL цієї лінії немає")
    if ancestry is None:
        return
    switch = next((lsn for parent, lsn in ancestry if f"{parent:08X}" == line), None)
    last = str(base.get("last_wal") or "")
    if switch is None:
        off = True
    else:
        off = max(_lsn(base["start_lsn"]), _lsn(base.get("checkpoint_lsn", "0/0"))) >= _lsn(switch)
        if "end_lsn" in base:
            off = off or _lsn(base["end_lsn"]) > _lsn(switch)
        elif SEGMENT.fullmatch(last) and timeline_of(last) == line:
            off = off or number_of(last) > _switch_segment(switch)
    if off:
        raise BackupError(f"базова копія {base['label']} поза шляхом відновлення: її знято на лінії {line} після перемикання на "
                          f"{newest} (старий лідер працював далі). Зніміть нову базову копію з нинішнього лідера")


def _chain_gaps(by_timeline: dict[str, list[int]], newest: str, ancestry: list[list[Any]], since: int) -> list[tuple[str, int, int]]:
    """Пропуски на шляху відновлення до найновішої лінії: (лінія, перший, останній сегмент). Кожна лінія відповідає лише за свій
    проміжок, від свого початку до перемикання: дописане старим лідером пізніше й чужі відгалуження нічого не замінюють.
    Стерте очищенням (раніше за найстаріший сегмент архіву) пропуском не є, але потрібне базовій копії (від since) не стирається."""
    spans, begin = [], 0
    for parent, lsn in ancestry:
        switch = _switch_segment(lsn)
        spans.append((f"{parent:08X}", begin, switch - 1))
        begin = switch
    spans.append((newest, begin, max(by_timeline[newest])))
    oldest = min(n for tl, _, _ in spans for n in by_timeline.get(tl, []))
    if since:
        oldest = min(oldest, since)
    gaps = []
    for tl, first, last in spans:
        first = max(first, oldest)
        have = sorted(n for n in set(by_timeline.get(tl, [])) if first <= n <= last)
        gaps += [(tl, a + 1, b - 1) for a, b in pairwise([first - 1, *have, last + 1]) if b - a > 1]
    return gaps


def _line_gaps(by_timeline: dict[str, list[int]], since: int) -> list[tuple[str, int, int]]:
    """Те саме без родоводу (архів зібрала старіша версія): нова лінія починається із сегмента, на якому перемкнулись, тобто
    не пізніше наступного після кінця старої."""
    gaps = []
    # останній сегмент попередньої часової лінії; для першої це початок потрібного базовій копії, якщо архів починається пізніше
    previous = [since - 1] if 0 < since < min(n for numbers in by_timeline.values() for n in numbers) else []
    for tl, numbers in sorted(by_timeline.items()):
        gaps += [(tl, a + 1, b - 1) for a, b in pairwise([*previous, *sorted(numbers)]) if b - a > 1]
        previous = [max(numbers)]
    return gaps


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
        if HISTORY.fullmatch(name) and (ancestry := ancestry_of(plain)):
            meta["history"] = ancestry   # перевірка не має ключа й сам файл історії прочитати не зможе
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


def wal_status(out_dir: Path, max_age_s: float, now: float | None = None, since: int = 0,
               base: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Для моніторингу: архів є, свіжий, без пропусків у ряді сегментів, файли цілі. BackupError з поясненням, якщо ні.
    Хеш звіряється лише в найновішого файлу (інакше кожна перевірка читала б увесь архів); у решти звіряється розмір.
    since: номер першого сегмента найновішої доброї базової копії. Пропуск, що закінчився раніше, вже не заважає відновленню
    з неї: він не збій, а лише перелічується в "gaps". Усе, починаючи з нього, має бути в архіві.
    base: опис самої цієї копії; тоді since береться з нього, а ще перевіряється, що копія лежить на шляху до найновішої лінії."""
    if base is not None:
        since = _switch_segment(base["start_lsn"])
    items: list[tuple[str, dict[str, Any]]] = []
    ancestries: dict[str, list[list[Any]]] = {}   # в архівах до цієї зміни родоводу немає
    for meta_path in sorted(out_dir.glob("*/*.age.json")):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta["created"], meta["size"], meta["sha256"] = float(meta["created"]), int(meta["size"]), str(meta["sha256"])
            if "history" in meta:
                if not is_ancestry(meta["history"], timeline_of(meta_path.name)):
                    raise ValueError("history")
                ancestries[timeline_of(meta_path.name)] = meta["history"]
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
    last_line = timeline_of(newest[0])
    # найновіша лінія, хай від неї є тільки файл історії: відновлення («latest») піде саме на неї
    timeline = max(timeline_of(n) for n, _ in items)
    if base is not None:
        _check_on_path(base, timeline, ancestries.get(timeline))
    if max(by_timeline[last_line]) < since:   # пропуску між сегментами тут не видно: після кінця архіву просто нічого немає
        raise BackupError(f"архів WAL кінчається раніше, ніж починається базова копія: немає сегмента {segment_name(last_line, since)}")
    found = (_chain_gaps(by_timeline, last_line, ancestries[last_line], since) if last_line in ancestries
             else _line_gaps(by_timeline, since))
    for tl, a, b in found:
        first, last = segment_name(tl, a), segment_name(tl, b)
        if b >= since:
            raise BackupError(f"у архіві WAL пропуск: немає сегмента {first} (до {last})")
        gaps.append((first, last))
    for tl in sorted(by_timeline):
        if tl != "00000001" and not any(n == f"{tl}.history" for n, _ in items):
            raise BackupError(f"немає файлу історії {tl}.history: без нього відновлення через перемикання неможливе")
    # свіжість лише за найновішою лінією: старий лідер, що пише далі, застою не ховає
    age = (time.time() if now is None else now) - max(m["created"] for n, m in items if timeline_of(n) == timeline)
    if age > max_age_s:
        raise BackupError(f"архів WAL застарів: останній сегмент {age:.0f} с тому, межа {max_age_s:g} с")
    return {"newest": newest[0], "age_s": age, "segments": len(segments), "gaps": gaps, "timeline": timeline}
