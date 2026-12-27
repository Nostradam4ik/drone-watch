"""Друга копія на ІНШІЙ машині: вона сама забирає зашифровані копії з машини копій і вважає ту машину зламаною.

Усе спершу лягає в .staging; приймається лише те, що сходиться з описом. Прийняте ніколи не перезаписується. Старе стирається за
ВІКОМ від отримання (годинник цієї машини), а не за кількістю: інакше зламане джерело витіснило б добрі копії фальшивими. Дві
найновіші добрі лишаються завжди, підозрілі (доказ) теж, і рік лишається перша добра копія кожного місяця: справно оформлені
фальшивки тривоги не піднімають, а давнішої історії стерти не повинні. Розшифрувати копії тут нічим.

Годинникові віримо лише поки він узгоджений зі збереженим: назад нічого не беремо; якщо після довгої перерви прийшло нове,
нічого не стираємо, доки оператор не перевірить час і не прибере файл clock-hold."""
import contextlib
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

from dronewatch.service.backup import BackupError, Manifest, read_manifests, sha256_of

NAME = re.compile(r"dronewatch-\d{8}T\d{6,12}Z(-suspect)?\.dump\.age")
MANIFEST_LIMIT = 64 * 1024
HOLD = "clock-hold"   # поки файл є, нічого не стирається
HELD_BACK = f"стирання зупинено після довгої перерви: перевірте час на цій машині й приберіть файл {HOLD}"
PRUNED = "pruned.txt"   # назви стертих за віком: те саме джерело не сміє повернути їх як нові
DAY_S = 86400.0
TAIL_DAYS = 365   # скільки живе перша копія місяця
MAX_RULES = 5000   # стільки назв стертого передається rsync правилами: командний рядок має межу
SKEW_S = 300      # дозволене розходження годинника з уже записаним часом отримання
FETCH_TIMEOUT_S = 6 * 3600   # уся передача; --timeout rsync ловить лише повну тишу


class PartialFetch(BackupError):
    """Передано не все (напр. один файл на джерелі не читається): що прийшло цілим, приймається, але нічого не стирається."""


@contextlib.contextmanager
def pull_lock(out: Path) -> Iterator[None]:
    """Один забір на каталог: розклад і ручний запуск не мають спільного .staging й не стирають передачу одне одного.
    Замок знімається сам, коли процес завершується. Без fcntl (Windows) замка нема: там забір не запускають."""
    out.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        yield
        return
    import fcntl

    with (out / ".pull.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise BackupError("інший забір у цьому каталозі ще триває: цей не запущено") from e
        yield


def pruned_rules(path: Path, name: re.Pattern[str], tail: str) -> list[str]:
    """Правила rsync «не надсилати» для назв зі списку стертого. Лише MAX_RULES останніх: список росте від того, що надсилало
    джерело, і без межі фальшиві назви зробили б командний рядок задовгим, а кожен забір збоєм. Решту відкине сам забір."""
    names = path.read_text(encoding="utf-8").split() if path.exists() else []
    return [f"--exclude=/{n}{tail}" for n in [n for n in names if name.fullmatch(n)][-MAX_RULES:]]


def rsync_args(source: str, staging: Path, held: Path, *, ssh_key: Path | None, known_hosts: Path | None, ssh_port: int,
               max_size: int) -> list[str]:
    """Лише нові чи змінені файли копій. Без --links і --delete: посилання не переносяться, на боці джерела нічого не чіпається."""
    args = ["rsync", "--recursive", "--times", f"--compare-dest={held.resolve()}", f"--max-size={max_size}", "--timeout=300",
            "--chmod=F600",
            # стерте за віком: --compare-dest знає лише те, що тут є, і без цього джерело надсилало б його щоразу знову
            *pruned_rules(held / PRUNED, NAME, "*"),
            "--exclude=*/", "--include=dronewatch-*.dump.age", "--include=dronewatch-*.dump.age.json", "--exclude=*"]
    if ssh_key is not None:
        args += ["-e", shlex.join(["ssh", "-p", str(ssh_port), "-i", str(ssh_key), "-o", f"UserKnownHostsFile={known_hosts}",
                                   "-o", "StrictHostKeyChecking=yes", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes"])]
    return [*args, source + "./" if source.endswith(":") else source.rstrip("/") + "/", f"{staging}/"]


def rsync_fetch(source: str, held: Path, *, ssh_key: Path | None, known_hosts: Path | None, ssh_port: int,
                max_size: int) -> Callable[[Path], None]:
    def fetch(staging: Path) -> None:
        args = rsync_args(source, staging, held, ssh_key=ssh_key, known_hosts=known_hosts, ssh_port=ssh_port, max_size=max_size)
        try:
            done = subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=FETCH_TIMEOUT_S)
        except subprocess.TimeoutExpired as e:
            raise BackupError("передача тривала задовго, її обірвано") from e
        except OSError as e:
            raise BackupError(f"не вдалося запустити rsync: {e.strerror}") from e
        if done.returncode != 0:
            # stderr містить текст ВІД ДЖЕРЕЛА: без переносів і керівних символів, щоб він не підробляв рядки логу
            said = "".join(c if c.isprintable() else " " for c in done.stderr.strip()[-500:])
            failure = PartialFetch if done.returncode in (23, 24) else BackupError   # 23, 24: частину файлів не передано
            raise failure(f"rsync завершився з кодом {done.returncode}, від нього: {said}")

    return fetch


def _regular(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def _source_manifest(path: Path, name: str) -> Manifest:
    """Опис від джерела, перевірений до останнього поля, яким тут користуються."""
    try:
        if not _regular(path) or path.stat().st_size > MANIFEST_LIMIT:
            raise ValueError("не файл або завеликий")
        m = json.loads(path.read_text(encoding="utf-8"))
        created, size = m["created"], m["size"]
        ok = (m["file"] == name and m["suspect"] is ("-suspect" in name) and isinstance(m["sha256"], str)
              and type(size) is int and type(created) in (int, float) and math.isfinite(created))
        if not ok:
            raise ValueError("поля не сходяться")
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError) as e:
        raise BackupError(f"{name}: непридатний опис копії") from e
    return m


def _flush(path: Path) -> None:
    """Щоб раптове вимкнення не лишило порожній файл там, де копія вже зарахована."""
    with path.open("rb+") as f:
        os.fsync(f.fileno())


def _flush_dir(path: Path) -> None:
    if os.name == "posix":   # Windows не дає відкрити каталог
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _set_aside_damaged(out: Path) -> list[str]:
    """Тутешній опис, який не читається (напр. після вимкнення світла), інакше валив би кожен забір. Відкладаємо його, а не
    стираємо: тоді rsync надішле опис знову, а файл копії буде перевірено заново."""
    problems = []
    for path in out.glob("dronewatch-*.dump.age.json"):
        try:
            m = json.loads(path.read_text(encoding="utf-8"))
            float(m["created"]), float(m["received"])
            if m["file"] != path.name.removesuffix(".json") or not isinstance(m["sha256"], str) or "suspect" not in m:
                raise ValueError("поля не сходяться")
        except (OSError, ValueError, KeyError, TypeError):
            path.replace(path.with_name(path.name + ".damaged"))
            problems.append(f"пошкоджений тутешній опис {path.name} відкладено як .damaged")
            print(problems[-1], file=sys.stderr)   # якщо далі впаде передача, це не має загубитись
    return problems


def _accept(staging: Path, out: Path, name: str, max_size: int, now: float, known: dict[str, Manifest]) -> bool:
    """True, якщо копію прийнято вперше. BackupError: з нею щось не так."""
    fetched, target, described = staging / name, out / name, staging / (name + ".json")
    held = known.get(name)
    if held is not None:
        changed = _regular(fetched) and sha256_of(fetched) != held["sha256"]
        if changed or (described.exists() and _source_manifest(described, name)["sha256"] != held["sha256"]):
            raise BackupError(f"{name}: джерело має під цією назвою інший вміст; тутешню копію не змінено")
        return False
    if not described.exists():
        return False   # дані без опису: джерело ще пише
    m = _source_manifest(described, name)
    # файл, що вже лежить тут, НІКОЛИ не замінюється, навіть без придатного опису (збій між записами, пошкодження): тоді перевіряється
    # саме він, і опис джерела приймається лише якщо сходиться з ним
    data = target if target.exists() or target.is_symlink() else fetched
    if data == target and _regular(fetched) and sha256_of(fetched) != m["sha256"]:
        raise BackupError(f"{name}: джерело має під цією назвою інший вміст; тутешній файл не змінено")
    if data == target and _regular(target) and sha256_of(target) != m["sha256"]:
        raise BackupError(f"{name}: тутешній файл без опису не збігається з тим, що каже джерело; його не змінено")
    if not _regular(data):
        raise BackupError(f"{name}: є опис, але немає файла копії")
    size = data.stat().st_size
    if size != m["size"] or size > max_size or sha256_of(data) != m["sha256"]:
        raise BackupError(f"{name}: файл не відповідає опису або більший за межу")
    data.chmod(0o600)
    _flush(data)
    if data != target:
        data.replace(target)
    meta = out / (name + ".json")
    local = {**m, "received": now}
    meta.with_suffix(".tmp").write_text(json.dumps(local, indent=1), encoding="utf-8")
    _flush(meta.with_suffix(".tmp"))
    meta.with_suffix(".tmp").replace(meta)
    _flush_dir(out)
    known[name] = local
    return True


def _age_order(m: Manifest) -> tuple[float, float]:
    return float(m["received"]), m["created"]


def _pruned(out: Path) -> set[str]:
    path = out / PRUNED
    return set(path.read_text(encoding="utf-8").split()) if path.exists() else set()


def _prune(out: Path, keep_days: float, now: float) -> None:
    good = sorted((m for m in read_manifests(out) if not m["suspect"]), key=_age_order)
    months: set[tuple[int, int]] = set()
    monthly: set[str] = set()
    for m in good:
        at = time.gmtime(float(m["received"]))
        if (at.tm_year, at.tm_mon) not in months:
            months.add((at.tm_year, at.tm_mon))
            monthly.add(m["file"])
    for m in good[:-2]:
        received = float(m["received"])
        if received >= now - keep_days * DAY_S or (m["file"] in monthly and received >= now - TAIL_DAYS * DAY_S):
            continue
        name = Path(m["file"]).name
        with (out / PRUNED).open("a", encoding="utf-8") as log:   # спершу запамʼятати, тоді стирати
            log.write(name + "\n")
        (out / (name + ".json")).unlink(missing_ok=True)
        (out / name).unlink(missing_ok=True)


def check_pulled(out: Path, max_age_hours: float, now: float | None = None) -> Manifest:
    """Для моніторингу другої машини: вік рахується від отримання, бо часу з джерела тут не довіряють."""
    manifests = sorted(read_manifests(out), key=_age_order)
    if not manifests:
        raise BackupError("копій немає")
    now = time.time() if now is None else now
    if float(manifests[-1]["received"]) > now + SKEW_S:   # інакше «майбутня» копія глушила б обидві тривоги нижче
        raise BackupError(f"годинник: {manifests[-1]['file']} отримана «в майбутньому»; перевірте час на цій машині")
    if (out / HOLD).exists():
        raise BackupError(HELD_BACK)
    if manifests[-1]["suspect"]:
        raise BackupError(f"найновіша копія підозріла: {manifests[-1]['file']}")
    latest = manifests[-1]
    age = (now - float(latest["received"])) / 3600
    if age > max_age_hours:
        raise BackupError(f"найновіша копія застаріла: отримана {age:.1f} год тому, межа {max_age_hours:g}")
    path = out / Path(latest["file"]).name
    if not path.is_file() or sha256_of(path) != latest["sha256"]:
        raise BackupError(f"файл копії {path.name} відсутній або пошкоджений")
    return latest


def pull(fetch: Callable[[Path], None], out: Path, *, keep_days: float = 30, max_age_hours: float = 26, max_size: int = 10 * 2**30,
         now: float | None = None) -> list[str]:
    """Один забір. fetch наповнює порожній каталог. Повертає назви прийнятих уперше; BackupError, якщо щось не так."""
    now = time.time() if now is None else now
    out.mkdir(parents=True, exist_ok=True)
    problems = _set_aside_damaged(out)
    known = {m["file"]: m for m in read_manifests(out)}   # один раз: перечитування на кожен файл росло квадратично
    newest = max((float(m["received"]) for m in known.values()), default=None)
    if newest is not None and now < newest - SKEW_S:
        raise BackupError("годинник цієї машини відстає від часу отримання збережених копій: нічого не взято й не стерто")
    gap = newest is not None and now - newest > max_age_hours * 3600   # стрибок годинника вперед чи довгий простій
    hold = out / HOLD
    ours = gap and not hold.exists()
    if ours:   # ДО приймання: збій посередині не сміє лишити прийняте «після стрибка» без позначки
        hold.write_text(HELD_BACK, encoding="utf-8")
    before = set(known)
    staging = out / ".staging"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir()
    accepted: list[str] = []
    partial = False
    try:
        try:
            fetch(staging)
        except PartialFetch as e:
            partial = True
            problems.append(str(e))
        pruned = _pruned(out)
        names = sorted({p.name.removesuffix(".json") for p in staging.iterdir()})
        for name in names:
            if not NAME.fullmatch(name) or name in pruned:
                continue
            try:
                if _accept(staging, out, name, max_size, now, known):
                    accepted.append(name)
            except BackupError as e:
                problems.append(str(e))
            except OSError as e:
                problems.append(f"{name}: {type(e).__name__}: {e.strerror}")
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        if ours and {m["file"] for m in read_manifests(out)} == before:
            hold.unlink(missing_ok=True)   # нічого нового не записано: перерву видно й наступного разу
    if gap and accepted:
        problems.append("попереднє отримання було давніше за межу віку: нічого не стерто")
    if not gap and not partial and not (out / HOLD).exists():
        _prune(out, keep_days, now)
    try:
        check_pulled(out, max_age_hours, now)
    except BackupError as e:
        problems.append(str(e))
    if problems:
        raise BackupError("; ".join(problems))
    return accepted
