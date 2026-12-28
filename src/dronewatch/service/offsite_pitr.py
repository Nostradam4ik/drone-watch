"""Друга копія для PITR: архів WAL (wal/) і базові копії (base/) з машини копій на ІНШУ машину.

Ті самі правила довіри, що для дампів (offsite.py): джерело вважається зламаним. Усе спершу лягає в .staging-pitr; приймається
лише те, що сходиться з описом (розмір, SHA-256, поля); прийняте ніколи не перезаписується, а інший вміст під відомою назвою це
збій. Старе стирається за ВІКОМ від отримання (годинник цієї машини), а не за кількістю: інакше зламане джерело витіснило б добрі
копії фальшивими. Дві найновіші добрі базові копії лишаються завжди, підозрілі (доказ) теж. Річного «хвоста» тут нема навмисно:
щомісячна базова копія потребувала б WAL за весь рік. Розшифрувати нічого не можна: ключа тут немає.

Каталог другої машини має ту саму розкладку, що на машині копій (wal/<ЛІНІЯ>/..., base/<МІТКА>/...), тож відновлення на мить
робить та сама команда pitr-restore з --out на цей каталог і приватним ключем age."""
import contextlib
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from dronewatch.service import walarchive
from dronewatch.service.backup import BackupError, read_manifests, sha256_of
from dronewatch.service.basebackup import LABEL, SEGMENT_BYTES, lsn_to_int, read_base_manifests
from dronewatch.service.offsite import (
    DAY_S,
    FETCH_TIMEOUT_S,
    HELD_BACK,
    HOLD,
    SKEW_S,
    PartialFetch,
    _flush,
    _flush_dir,
    _regular,
    pruned_rules,
)

STAGING = ".staging-pitr"
MANIFEST_LIMIT = 64 * 1024
WAL_MAX = 64 * 2**20   # сегмент 16 МБ, стиснутий і зашифрований: набагато менший; усе, що більше, це не сегмент
WAL_FILE = re.compile(r"([0-9A-F]{24}(?:\.partial)?|[0-9A-F]{8}\.history)\.age")
HEX64 = re.compile(r"[0-9a-f]{64}")
LSN = re.compile(r"[0-9A-F]{1,8}/[0-9A-F]{1,8}")
BASE_FILE = "base.tar.age"
PRUNED_BASES = "pruned-base.txt"   # мітки стертих за віком: те саме джерело не сміє повернути їх як нові
KEEP_GOOD_BASES = 2


def _load(path: Path, name: str) -> dict[str, Any]:
    try:
        if not _regular(path) or path.stat().st_size > MANIFEST_LIMIT:
            raise ValueError("не файл або завеликий")
        m = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(m, dict):
            raise ValueError("не обʼєкт")
        return m
    except (OSError, ValueError, RecursionError) as e:
        raise BackupError(f"{name}: непридатний опис") from e


def _common(m: dict[str, Any], name: str, limit: int) -> None:
    created, size, digest = m.get("created"), m.get("size"), m.get("sha256")
    if not (isinstance(created, int | float) and not isinstance(created, bool) and math.isfinite(created)
            and type(size) is int and 0 < size <= limit and isinstance(digest, str) and HEX64.fullmatch(digest)):
        raise BackupError(f"{name}: поля опису не сходяться")


def _wal_manifest(path: Path, name: str) -> dict[str, Any]:
    m = _load(path, name)
    plain = m.get("plain_sha256")
    if m.get("file") != name or (plain is not None and not (isinstance(plain, str) and HEX64.fullmatch(plain))):
        raise BackupError(f"{name}: поля опису не сходяться")
    if "history" in m and not walarchive.is_ancestry(m["history"], walarchive.timeline_of(name)):
        raise BackupError(f"{name}: поля опису не сходяться")
    _common(m, name, WAL_MAX)
    return {"file": name, "created": float(str(m["created"])), "sha256": m["sha256"], "size": m["size"],
            **({"plain_sha256": plain} if plain else {}), **({"history": m["history"]} if "history" in m else {})}


def _base_manifest(path: Path, label: str, limit: int) -> dict[str, Any]:
    name = f"base/{label}"
    m = _load(path, name)
    ok = (m.get("label") == label and m.get("file") == BASE_FILE and type(m.get("suspect")) is bool
          and isinstance(m.get("start_lsn"), str) and LSN.fullmatch(m["start_lsn"])
          and type(m.get("timeline")) is int and m["timeline"] >= 1
          and all(isinstance(m[k], str) and LSN.fullmatch(m[k]) for k in ("checkpoint_lsn", "end_lsn") if k in m))
    if not ok:
        raise BackupError(f"{name}: поля опису не сходяться")
    _common(m, name, limit)
    finished, problem, recipient = m.get("finished"), m.get("problem"), m.get("recipient")
    last_wal, rows, head = m.get("last_wal"), m.get("audit_rows"), m.get("audit_head")
    if not ((finished is None or (isinstance(finished, int | float) and not isinstance(finished, bool) and math.isfinite(finished)))
            and (problem is None or (isinstance(problem, str) and len(problem) <= 500))
            and type(m.get("wal_only", False)) is bool
            and (recipient is None or (isinstance(recipient, str) and len(recipient) <= 200))
            and (last_wal is None or (isinstance(last_wal, str) and walarchive.SEGMENT.fullmatch(last_wal)))
            and (rows is None or type(rows) is int) and (head is None or (isinstance(head, str) and len(head) <= 200))):
        raise BackupError(f"{name}: поля опису не сходяться")
    # лише відомі поля: читачі (read_base_manifests, відновлення) не повинні спотикатись об чуже
    keep = ("label", "file", "created", "finished", "suspect", "problem", "wal_only", "sha256", "size", "recipient", "start_lsn",
            "timeline", "last_wal", "checkpoint_lsn", "end_lsn", "audit_rows", "audit_head")
    return {k: m[k] for k in keep if k in m}


def _unneeded(name: str, oldest: dict[str, Any]) -> bool:
    """Сегмент старший за початок найстарішої збереженої базової копії (на її й ранішій лініях): відновленню він не потрібен.
    Файли історії й пізніші лінії лишаються: вони потрібні для відновлення через перемикання."""
    stem = name.removesuffix(".partial")
    if not walarchive.SEGMENT.fullmatch(stem) or walarchive.timeline_of(stem) > f"{int(oldest['timeline']):08X}":
        return False
    return walarchive.number_of(stem) < lsn_to_int(oldest["start_lsn"]) // SEGMENT_BYTES


def _received(m: dict[str, Any]) -> float | None:
    """Час отримання з тутешнього опису. None: немає чи нерозбірливий, напр. теку скопіювали руками, а не забором."""
    value = m.get("received")
    ok = isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)
    return float(value) if ok and value is not None else None


def _good_bases(out: Path) -> list[dict[str, Any]]:
    """Добрі базові копії від найстарішої. Усе, прийняте за один забір, має той самий час отримання, тож за рівності: час від
    джерела, тоді мітка (вона рядок із дати): порядок не залежить від того, як файлова система віддає каталог."""
    ordered = sorted(read_base_manifests(out), key=lambda m: (_received(m) or m["created"], m["created"], m["label"]))
    return [m for m in ordered if not m["suspect"]]


def _write_json(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    _flush(tmp)
    tmp.replace(path)


def _accept_wal(staged: Path, folder: Path, name: str, now: float) -> bool:
    """True, якщо файл прийнято вперше. BackupError: з ним щось не так."""
    fetched, described = staged / name, staged / (name + ".json")
    target, meta = folder / name, folder / (name + ".json")
    if meta.exists():
        held = _load(meta, name)
        if (_regular(fetched) and sha256_of(fetched) != held.get("sha256")) or \
                (described.exists() and _wal_manifest(described, name)["sha256"] != held.get("sha256")):
            raise BackupError(f"{name}: джерело має під цією назвою інший вміст; тутешній файл не змінено")
        return False
    if not described.exists():
        return False   # дані без опису: джерело ще пише
    m = _wal_manifest(described, name)
    data = target if target.exists() or target.is_symlink() else fetched   # лишок збою між записами перевіряється, а не замінюється
    if not _regular(data):
        raise BackupError(f"{name}: є опис, але немає файла")
    if data.stat().st_size != m["size"] or sha256_of(data) != m["sha256"]:
        raise BackupError(f"{name}: файл не відповідає опису або більший за межу")
    data.chmod(0o600)
    _flush(data)
    folder.mkdir(parents=True, exist_ok=True)
    if data != target:
        data.replace(target)
    _write_json(meta, {**m, "received": now})
    os.utime(meta, (now, now))   # check_pitr судить про свіжість WAL за часом запису опису, а не читає тисячі файлів
    _flush_dir(folder)
    return True


def _accept_base(staged: Path, folder: Path, label: str, max_size: int, now: float) -> bool:
    fetched, described = staged / BASE_FILE, staged / "manifest.json"
    meta, target = folder / "manifest.json", folder / BASE_FILE
    if meta.exists():
        held = _load(meta, f"base/{label}")
        if (_regular(fetched) and sha256_of(fetched) != held.get("sha256")) or \
                (described.exists() and _base_manifest(described, label, max_size)["sha256"] != held.get("sha256")):
            raise BackupError(f"base/{label}: джерело має під цією міткою інший вміст; тутешню копію не змінено")
        return False
    if not described.exists():
        return False
    m = _base_manifest(described, label, max_size)
    data = target if target.exists() or target.is_symlink() else fetched
    if not _regular(data):
        raise BackupError(f"base/{label}: є опис, але немає файла копії")
    if data.stat().st_size != m["size"] or sha256_of(data) != m["sha256"]:
        raise BackupError(f"base/{label}: файл не відповідає опису або більший за межу")
    data.chmod(0o600)
    _flush(data)
    folder.mkdir(parents=True, exist_ok=True)
    if data != target:
        data.replace(target)
    _write_json(meta, {**m, "received": now})   # опис останнім: без нього копія не вважається прийнятою
    _flush_dir(folder)
    return True


def _newest_received(out: Path) -> float | None:
    """Найпізніший час отримання серед дампів, базових копій і файлів WAL (останнє: за часом запису тутешнього опису)."""
    times = [float(m["received"]) for m in read_manifests(out) if "received" in m]
    times += [t for m in read_base_manifests(out) if (t := _received(m)) is not None]
    times += [p.stat().st_mtime for p in (out / "wal").glob("*/*.age.json")]
    return max(times, default=None)


def _pruned_labels(out: Path) -> set[str]:
    path = out / PRUNED_BASES
    return set(path.read_text(encoding="utf-8").split()) if path.exists() else set()


def _prune(out: Path, keep_days: float, now: float) -> None:
    good = _good_bases(out)
    keep = {m["label"] for m in good[-KEEP_GOOD_BASES:]} | {m["label"] for m in good if (_received(m) or now) >= now - keep_days * DAY_S}
    for m in good:
        if m["label"] not in keep:
            with (out / PRUNED_BASES).open("a", encoding="utf-8") as log:   # спершу запамʼятати, тоді стирати
                log.write(m["label"] + "\n")
            shutil.rmtree(out / "base" / m["label"], ignore_errors=True)
    kept = [m for m in good if m["label"] in keep]
    if not kept:
        return
    for meta in (out / "wal").glob("*/*.age.json"):
        name = meta.name.removesuffix(".json")
        if all(_unneeded(name.removesuffix(".age"), b) for b in kept):   # потрібен хоч одній збереженій копії: лишається
            meta.unlink(missing_ok=True)
            (meta.parent / name).unlink(missing_ok=True)


def _below(limit: str) -> list[str]:
    """Шаблони rsync, що разом описують усі шістнадцяткові рядки тієї ж довжини, менші за limit: спільний початок, тоді менша цифра."""
    return [limit[:i] + "[" + "0123456789ABCDEF"[:int(c, 16)] + "]" + "?" * (len(limit) - i - 1)
            for i, c in enumerate(limit) if c != "0"]


def _arriving(staging: Path, out: Path, max_size: int) -> list[dict[str, Any]]:
    """Описи добрих базових копій, що щойно прийшли й можуть бути прийняті цим забором. Файл самої копії тут не звіряється:
    якщо її не приймуть, найгірше, що буде, це кілька зайвих сегментів у передачі."""
    pruned, found = _pruned_labels(out), []
    for path in (staging / "base").glob("*/manifest.json"):
        label = path.parent.name
        if path.parent.is_symlink() or not LABEL.fullmatch(label) or label in pruned:
            continue
        with contextlib.suppress(BackupError):   # про непридатний опис скаже приймання
            found.append(_base_manifest(path, label, max_size))
    return [m for m in found if not m["suspect"]]


def _already_dropped(out: Path, part: str, arriving: Sequence[dict[str, Any]] = ()) -> list[str]:
    """Правила rsync для того, що pull_pitr однаково не прийме: стерті за віком базові копії й WAL, старший за всі збережені.
    --compare-dest знає лише те, що тут Є, тож без них джерело, яке зберігає довше, надсилало б стерте щоразу знову.
    WAL описано шаблонами, а не поіменно: кількість правил не залежить від чисел, які назвало джерело.
    arriving: копії, що приходять цим самим забором. Їхній WAL теж потрібен: перевірка дивиться від найновішої копії й про
    дірку під старішою не скаже, а джерело могло б стерти ті сегменти до наступного забору."""
    if part == "base":
        return pruned_rules(out / PRUNED_BASES, LABEL, "/")
    good = [*_good_bases(out), *arriving]
    if not good:
        return []
    # те саме, що _unneeded для КОЖНОЇ копії: лінія не пізніша за найранішу з ліній і номер менший за найменший початок
    line = min(int(m["timeline"]) for m in good)
    first = min(lsn_to_int(m["start_lsn"]) // SEGMENT_BYTES for m in good)
    lines = _below(f"{min(line + 1, 0xFFFFFFFF):08X}")
    return [f"--exclude=/{tl}/{'?' * 8}{number}.*" for tl in lines for number in _below(walarchive.segment_name("", first))]


def _sub(source: str, part: str) -> str:
    return source + part + "/" if source.endswith(":") else source.rstrip("/") + "/" + part + "/"


def rsync_fetch_pitr(source: str, out: Path, *, ssh_key: Path | None, known_hosts: Path | None, ssh_port: int,
                     max_size: int) -> Callable[[Path], None]:
    """Дві передачі: base/ (base.tar.age й manifest.json), тоді wal/ (файли .age й .age.json). Без --links і --delete.
    Копії першими: від них залежить, який WAL потрібен."""
    def fetch(staging: Path) -> None:
        failure: BackupError | None = None
        for part, wanted in (("base", [BASE_FILE, "manifest.json"]), ("wal", ["*.age", "*.age.json"])):
            held = out / part
            held.mkdir(parents=True, exist_ok=True)
            args = ["rsync", "--recursive", "--times", f"--compare-dest={held.resolve()}", f"--max-size={max_size}", "--timeout=300",
                    "--chmod=F600", "--prune-empty-dirs", *_already_dropped(out, part, _arriving(staging, out, max_size)),
                    "--include=*/", *[f"--include={w}" for w in wanted], "--exclude=*"]
            if ssh_key is not None:
                args += ["-e", shlex.join(["ssh", "-p", str(ssh_port), "-i", str(ssh_key), "-o", f"UserKnownHostsFile={known_hosts}",
                                           "-o", "StrictHostKeyChecking=yes", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes"])]
            dest = staging / part
            dest.mkdir(exist_ok=True)
            try:
                done = subprocess.run([*args, _sub(source, part), f"{dest}/"], capture_output=True, text=True, errors="replace",
                                      timeout=FETCH_TIMEOUT_S)
            except subprocess.TimeoutExpired as e:
                raise BackupError("передача тривала задовго, її обірвано") from e
            except OSError as e:
                raise BackupError(f"не вдалося запустити rsync: {e.strerror}") from e
            if done.returncode != 0:
                said = "".join(c if c.isprintable() else " " for c in done.stderr.strip()[-500:])   # текст ВІД ДЖЕРЕЛА
                code = PartialFetch if done.returncode in (23, 24) else BackupError
                failure = failure or code(f"rsync ({part}) завершився з кодом {done.returncode}, від нього: {said}")
                if code is BackupError:
                    raise failure
        if failure:
            raise failure

    return fetch


def check_pitr(out: Path, max_age_hours: float, base_max_age_hours: float, now: float | None = None) -> dict[str, Any]:
    """Для моніторингу другої машини: свіжа добра базова копія, свіжий WAL без пропусків від її початку, файли цілі.
    Вік рахується від отримання (годинник цієї машини)."""
    now = time.time() if now is None else now
    if (out / HOLD).exists():
        raise BackupError(HELD_BACK)
    good = _good_bases(out)
    if not good:
        raise BackupError("добрих базових копій немає")
    for m in good:   # усі, не лише найновіша: за цим часом стирається старе, а здогад міг би стерти придатне
        if _received(m) is None:
            raise BackupError(f"base/{m['label']}: в описі немає часу отримання (теку скопійовано руками?). Перенесіть її вбік: "
                              "наступний забір візьме копію з джерела сам")
    base = good[-1]
    received = _received(base) or 0.0
    age = (now - received) / 3600
    if received > now + SKEW_S:
        raise BackupError(f"годинник: base/{base['label']} отримана «в майбутньому»; перевірте час на цій машині")
    if age > base_max_age_hours:
        raise BackupError(f"найновіша базова копія застаріла: отримана {age:.1f} год тому, межа {base_max_age_hours:g}")
    path = out / "base" / base["label"] / BASE_FILE
    if not path.is_file() or sha256_of(path) != base["sha256"]:
        raise BackupError(f"файл базової копії {base['label']} відсутній або пошкоджений")
    w = walarchive.wal_status(out / "wal", math.inf, now=now, base=base)   # від щойно перевіреної копії: пропуски, розміри, хеш
    newest = max((p.stat().st_mtime for p in (out / "wal" / w["timeline"]).glob("*.age.json")), default=0.0)   # час запису тутешнього опису
    if now - newest > max_age_hours * 3600:
        raise BackupError(f"найновіший сегмент WAL отриманий {(now - newest) / 3600:.1f} год тому, межа {max_age_hours:g}")
    return {"base": base["label"], "newest_wal": w["newest"], "segments": w["segments"], "gaps": w["gaps"]}


def pull_pitr(fetch: Callable[[Path], None], out: Path, *, keep_days: float = 14, max_age_hours: float = 26,
              base_max_age_hours: float = 26, max_size: int = 10 * 2**30, now: float | None = None) -> list[str]:
    """Один забір wal/ і base/. fetch наповнює порожній каталог (wal/..., base/...). Повертає прийняте вперше;
    BackupError, якщо щось не так. Базові копії приймаються першими: від них залежить, який WAL ще потрібен."""
    now = time.time() if now is None else now
    for what, value in (("keep_days", keep_days), ("max_age_hours", max_age_hours), ("base_max_age_hours", base_max_age_hours)):
        if not (math.isfinite(value) and value > 0):   # 0, мінус чи NaN стерли б (або ніколи не стерли б) усе понад дві копії
            raise BackupError(f"{what} має бути скінченним і додатним, а є {value}")
    out.mkdir(parents=True, exist_ok=True)
    newest = _newest_received(out)   # годинник судимо за дампами І за власним станом PITR
    if newest is not None and now < newest - SKEW_S:
        raise BackupError("годинник цієї машини відстає від часу отримання збережених копій: нічого не взято й не стерто")
    if newest is not None and now - newest > max_age_hours * 3600 and not (out / HOLD).exists():
        # довга перерва чи стрибок годинника вперед: за віком усе стало б «старим». Як у забору дампів, нічого не стираємо, доки
        # оператор не перевірить час і не прибере clock-hold. Свій стан тут, бо забір дампів міг зняти позначку (у нього нічого нового)
        (out / HOLD).write_text(HELD_BACK, encoding="utf-8")
    staging = out / STAGING
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir()
    accepted: list[str] = []
    problems: list[str] = []
    partial = False
    try:
        try:
            fetch(staging)
        except PartialFetch as e:
            partial = True
            problems.append(str(e))
        pruned = _pruned_labels(out)
        for folder in sorted(p for p in (staging / "base").glob("*") if p.is_dir() and not p.is_symlink()):
            label = folder.name
            if not LABEL.fullmatch(label) or label in pruned:
                continue
            try:
                if _accept_base(folder, out / "base" / label, label, max_size, now):
                    accepted.append(f"base/{label}")
            except BackupError as e:
                problems.append(str(e))
            except OSError as e:
                problems.append(f"base/{label}: {type(e).__name__}: {e.strerror}")
        good = _good_bases(out)
        for tl_dir in sorted(p for p in (staging / "wal").glob("*") if p.is_dir() and not p.is_symlink()):
            names = sorted({p.name.removesuffix(".json") for p in tl_dir.iterdir()})
            for name in names:
                stem = WAL_FILE.fullmatch(name)
                if not stem or stem.group(1)[:8] != tl_dir.name or (good and all(_unneeded(stem.group(1), b) for b in good)):
                    continue
                try:
                    if _accept_wal(tl_dir, out / "wal" / tl_dir.name, name, now):
                        accepted.append(f"wal/{tl_dir.name}/{name}")
                except BackupError as e:
                    problems.append(str(e))
                except OSError as e:
                    problems.append(f"{name}: {type(e).__name__}: {e.strerror}")
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    try:
        check_pitr(out, max_age_hours, base_max_age_hours, now)
        usable = True
    except BackupError as e:
        problems.append(str(e))
        usable = False
    # Стираємо лише коли ЦЕЙ забір був чистим і набір для відновлення (свіжа добра копія з безперервним WAL) перевірено: інакше
    # остання придатна точка відновлення могла б зникнути разом зі «старим», а забір лише повідомив би про збій.
    if usable and not problems and not partial and not (out / HOLD).exists():
        _prune(out, keep_days, now)
    if problems:
        raise BackupError("; ".join(problems))
    return accepted

