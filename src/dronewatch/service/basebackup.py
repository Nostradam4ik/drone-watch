"""Фізичні базові копії для PITR: pg_basebackup -> шифрування age -> пробне відновлення на одноразовому сервері.

Копія зараховується лише так: pg_basebackup (формат plain, WAL із копії, тож без архіву й ключа) -> tar | age у <копії>/base/<мітка>/
(відкритий текст лише в tmpfs) -> сервер PostgreSQL на розпакованій копії лише з unix-сокетом і НАШИМИ конфігами -> перевірка таблиць
і ланцюжка журналу дій тим самим кодом, що для дампів, під роллю без привілеїв -> в архіві WAL уже є сегменти від початку копії
до її кінця. Каталог даних недовіренний так само, як дамп: хто зламав кластер, міг покласти в нього postgresql.conf чи
postgresql.auto.conf із archive_command, shared_preload_libraries тощо, тож конфіги НЕ беруться з копії, а пишуться заново."""
import contextlib
import getpass
import json
import os
import posixpath
import re
import secrets
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

from dronewatch.service import walarchive
from dronewatch.service.backup import (
    STATEMENT_TIMEOUT_S,
    BackupError,
    Manifest,
    _history_problem,
    _tool,
    _verify_restored,
    check_recipient,
    sha256_of,
)
from dronewatch.service.store import StoreError

SEGMENT_BYTES = walarchive.SEGMENT_BYTES
LABEL = re.compile(r"\d{8}T\d{9}Z")
VERIFY_ROLE = "dw_verify"
LEFTOVERS = frozenset({".base.tar.age.partial", "base.tar.age", "manifest.json.tmp"})   # усе, що лишає недороблена копія
ABANDONED_S = 12 * 3600   # стільки без жодного запису: копія вже не робиться (шифрування пише постійно, перевірка триває хвилини)


def lsn_to_int(lsn: str) -> int:
    hi, lo = lsn.split("/")
    return (int(hi, 16) << 32) | int(lo, 16)


def parse_backup_label(text: str) -> tuple[str, int]:
    """(початкова позиція WAL, часова лінія) з файлу backup_label."""
    start = re.search(r"^START WAL LOCATION: ([0-9A-F]+/[0-9A-F]+)", text, re.M)
    timeline = re.search(r"^START TIMELINE: (\d+)", text, re.M)
    if not start or not timeline:
        raise BackupError("у копії немає початкової позиції WAL (backup_label)")
    return start.group(1), int(timeline.group(1))


def recovery_bounds(label_text: str, pg_manifest: Path, timeline: int) -> dict[str, str]:
    """Контрольна точка й точний кінець копії (перевірка порівнює їх із точкою перемикання). Чого не знайшлось, того немає:
    здогад гірший, бо перевірка тоді судить обережніше, за номером останнього сегмента."""
    found = {}
    checkpoint = re.search(r"^CHECKPOINT LOCATION: ([0-9A-F]+/[0-9A-F]+)", label_text, re.M)
    if checkpoint:
        found["checkpoint_lsn"] = checkpoint.group(1)
    try:
        ranges = json.loads(pg_manifest.read_text(encoding="utf-8"))["WAL-Ranges"]
        ends = [r["End-LSN"] for r in ranges if r["Timeline"] == timeline]
        found["end_lsn"] = max((e for e in ends if walarchive.LSN.fullmatch(e)), key=lsn_to_int)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return found


def segments_between(timeline: int, start_lsn: str, end_segment: str) -> list[str]:
    """Імена сегментів від того, що містить start_lsn, до end_segment включно."""
    first = lsn_to_int(start_lsn) // SEGMENT_BYTES
    last = walarchive.number_of(end_segment)
    if last < first:
        raise BackupError("кінець копії раніше за її початок")
    return [walarchive.segment_name(f"{timeline:08X}", n) for n in range(first, last + 1)]


def read_base_manifests(out: Path) -> list[Manifest]:
    found = []
    for path in (out / "base").glob("*/manifest.json"):
        try:
            m = json.loads(path.read_text(encoding="utf-8"))
            m["created"], m["label"], m["suspect"] = float(m["created"]), str(m["label"]), bool(m["suspect"])
            m["finished"] = float(m.get("finished", m["created"]))
            if not LABEL.fullmatch(m["label"]) or path.parent.name != m["label"]:
                raise ValueError("мітка")
        except (OSError, ValueError, KeyError, TypeError) as e:
            raise BackupError(f"пошкоджений опис базової копії {path.parent.name}") from e
        found.append(m)
    return sorted(found, key=lambda m: m["created"])


def prune_bases(out: Path, keep: int) -> None:
    """Лишає keep найновіших добрих базових копій і WAL, потрібний найстарішій із них. Підозрілі копії не чіпає."""
    if keep < 2:
        raise BackupError("keep: щонайменше 2 базові копії")
    good = [m for m in read_base_manifests(out) if not m["suspect"]]
    for m in good[:-keep]:
        shutil.rmtree(out / "base" / m["label"], ignore_errors=True)
    kept = good[-keep:]
    if kept:
        prune_wal(out, kept[0])


def prune_unusable_bases(out: Path) -> None:
    """Копії, яким бракує лише WAL (приймач лежить), інакше накопичувались би щодня, доки не скінчиться диск: лишається найновіша.
    Підозрілі з будь-якої іншої причини (журнал) не чіпаються."""
    for m in [m for m in read_base_manifests(out) if m.get("wal_only")][:-1]:
        shutil.rmtree(out / "base" / m["label"], ignore_errors=True)


def prune_abandoned_bases(out: Path) -> None:
    """Копію, вбиту посеред роботи (SIGKILL, вимкнення), прибрати нікому: опису в неї немає, тож решта коду її не бачить, а місце
    вона займає. Стираються лише каталоги з нашою міткою, без опису, з нашими файлами й давно без запису: поруч може йти інша копія."""
    for folder in (out / "base").glob("*"):
        if not LABEL.fullmatch(folder.name) or folder.is_symlink() or not folder.is_dir():
            continue
        try:
            files = list(folder.iterdir())
            stats = [p.lstat() for p in files]
            last_write = max(st.st_mtime for st in [folder.lstat(), *stats])
        except FileNotFoundError:   # інша копія саме дописала чи прибрала свій файл: вона жива
            continue
        ours = {p.name for p in files} <= LEFTOVERS and all(stat.S_ISREG(st.st_mode) for st in stats)
        if ours and time.time() - last_write > ABANDONED_S:
            # не rmtree: стирається лише перевірене, а каталог, де зʼявилось щось іще, rmdir не чіпає
            with contextlib.suppress(OSError):
                for p in files:
                    p.unlink()
                folder.rmdir()


def newest_good_base(out: Path) -> Manifest | None:
    """Опис найновішої доброї базової копії: від неї залежить, який WAL ще потрібен."""
    good = [m for m in read_base_manifests(out) if not m["suspect"]]
    return good[-1] if good else None


def prune_wal(out: Path, oldest: Manifest) -> None:
    """Видаляє з архіву сегменти, старіші за початок найстарішої збереженої копії (на її й ранішій часових лініях).
    Пізніші лінії й файли історії лишаються: вони потрібні для відновлення через перемикання."""
    first = lsn_to_int(oldest["start_lsn"]) // SEGMENT_BYTES
    timeline = f"{int(oldest['timeline']):08X}"
    for meta in (out / "wal").glob("*/*.age.json"):
        name = meta.name[:-len(".age.json")]
        stem = name.removesuffix(".partial")
        if not walarchive.SEGMENT.fullmatch(stem) or walarchive.timeline_of(stem) > timeline:
            continue
        if walarchive.number_of(stem) < first:
            meta.unlink(missing_ok=True)
            (meta.parent / (name + ".age")).unlink(missing_ok=True)


def _clean_env() -> dict[str, str]:
    """Середовище сервера з недовіреною копією: без паролів і ключів, що є в середовищі контейнера."""
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C"}


def _run(args: list[str], env: dict[str, str], stdin: str | None = None) -> None:
    try:
        done = subprocess.run(args, env=env, input=stdin, capture_output=True, text=True, errors="replace")
    except OSError as e:
        raise BackupError(f"не вдалося запустити {args[0]}: {e.strerror}") from e
    if done.returncode != 0:
        raise BackupError(f"{args[0]} завершився з кодом {done.returncode}: {done.stderr.strip()[-500:]}")


def _extract_safe(source: IO[bytes], dest: Path) -> None:
    """Розпаковує tar із потоку. Лише звичайні файли й каталоги: жодних символічних чи жорстких посилань і пристроїв
    (інакше наші конфіги потрапили б за межі каталогу), шляхи не виходять за dest (filter='data')."""
    try:
        with tarfile.open(fileobj=source, mode="r|") as tf:
            for member in tf:
                if not (member.isfile() or member.isdir()):
                    raise BackupError(f"у базовій копії неприпустимий запис {member.name!r} (посилання чи пристрій)")
                name = posixpath.normpath(member.name)   # так само, як це зробить розпаковка: "./a/../tablespace_map" -> "tablespace_map"
                if name == ".." or name.startswith(("/", "../")):
                    raise BackupError(f"у базовій копії неприпустимий шлях {member.name!r}")
                empty_map = name == "tablespace_map" and member.isfile() and member.size == 0   # так кладе кожна tar-копія
                if (name == "tablespace_map" and not empty_map) or name.startswith("pg_tblspc/"):
                    # tablespace_map сервер при старті перетворює на символічні посилання на довільні шляхи
                    raise BackupError("у базовій копії є табличні простори (tablespace_map, pg_tblspc): не підтримується")
                tf.extract(member, dest, filter="data")
    except (tarfile.TarError, OSError) as e:
        raise BackupError(f"розпакувати базову копію не вдалось: {e}") from e
    # другий рубіж, незалежно від імен у архіві: ні непорожнього tablespace_map, ні вмісту pg_tblspc
    tblspc = dest / "pg_tblspc"
    ts_map = dest / "tablespace_map"
    bad_map = ts_map.exists() and (not ts_map.is_file() or ts_map.stat().st_size > 0)
    if bad_map or (tblspc.exists() and (tblspc.is_symlink() or any(tblspc.iterdir()))):
        raise BackupError("у базовій копії є табличні простори (tablespace_map, pg_tblspc): не підтримується")


def _write_fresh(path: Path, text: str) -> None:
    """Створює наш файл наново: старий (хай і посилання) видаляється, а запис не йде за посиланням."""
    path.unlink(missing_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


@contextlib.contextmanager
def scratch_server(datadir: Path, work: Path, database: str = "dronewatch") -> Iterator[tuple[str, str]]:
    """Запускає PostgreSQL на розпакованій копії (лише unix-сокет, конфіги наші) і дає (conninfo, пароль) ролі без привілеїв."""
    sock = work / "sock"
    sock.mkdir(mode=0o700)
    for stale in ("recovery.signal", "standby.signal", "recovery.conf", "postmaster.pid", "postmaster.opts"):
        (datadir / stale).unlink(missing_ok=True)
    _write_fresh(datadir / "postgresql.conf",
        f"listen_addresses = ''\nunix_socket_directories = '{sock}'\nunix_socket_permissions = 0700\nssl = off\narchive_mode = off\n"
        "shared_preload_libraries = ''\nfsync = off\nsynchronous_commit = off\nfull_page_writes = off\n"
        f"max_connections = 20\nstatement_timeout = '{STATEMENT_TIMEOUT_S}s'\n")
    _write_fresh(datadir / "postgresql.auto.conf", "")
    _write_fresh(datadir / "pg_ident.conf", "")
    _write_fresh(datadir / "pg_hba.conf", f"local all postgres peer\nlocal all {VERIFY_ROLE} scram-sha-256\n")
    datadir.chmod(0o700)
    log = work / "server.log"
    env = _clean_env()
    password = secrets.token_hex(24)
    try:
        # Роль і право входу створюються в однокористувацькому режимі на template0: суперкористувач НЕ підключається до баз із копії
        # (подієві тригери, налаштування ролей і функції з копії виконувались би з його правами). Каталоги ролей спільні для всіх баз.
        setup = "\n".join([
            f"CREATE ROLE {VERIFY_ROLE} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD '{password}';",
            f"GRANT pg_read_all_data TO {VERIFY_ROLE};",
            f"ALTER ROLE {VERIFY_ROLE} SET statement_timeout = '{STATEMENT_TIMEOUT_S}s';",
            f"GRANT CONNECT ON DATABASE {database} TO {VERIFY_ROLE};", ""])
        _run(["postgres", "--single", "-D", str(datadir), "template0"], env, stdin=setup)
        _run(["pg_ctl", "-D", str(datadir), "-w", "-t", "300", "-l", str(log), "start"], env)
        yield f"host={sock} dbname={database} user={VERIFY_ROLE}", password
    finally:
        with contextlib.suppress(BackupError):
            _run(["pg_ctl", "-D", str(datadir), "-m", "immediate", "-w", "stop"], env)


def _encrypt_tree(src: Path, dest: Path, recipient: str) -> None:
    """tar | age: відкритий текст лише в каналі між процесами."""
    tar = subprocess.Popen(["tar", "-C", str(src), "-cf", "-", "."], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    age = subprocess.Popen(["age", "--encrypt", "--recipient", recipient, f"--output={dest}"], stdin=tar.stdout,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert tar.stdout is not None
    tar.stdout.close()
    _, age_err = age.communicate()
    tar_err = tar.stderr.read() if tar.stderr else b""
    if tar.wait() != 0 or age.returncode != 0:
        raise BackupError(f"шифрування базової копії не вдалось: {(tar_err + age_err).decode(errors='replace').strip()[-300:]}")


def _fetch_base(dsn: str, password: str | None, work: Path) -> Path:
    """pg_basebackup у форматі tar, а не plain: plain кладе табличні простори за їхніми абсолютними шляхами з джерела, тобто будь-де
    на машині копій. У tar вони лежать окремими файлами <oid>.tar у нашому каталозі; такі копії не підтримуються й відхиляються."""
    tars = work / "tar"
    _tool(["pg_basebackup", f"--dbname={dsn}", "-D", str(tars), "-Ft", "-X", "fetch", "-c", "fast", "--no-password"], password)
    extra = sorted(p.name for p in tars.iterdir() if p.name not in ("base.tar", "backup_manifest"))
    if extra or not (tars / "base.tar").is_file():
        what = ", ".join(extra) or "немає base.tar"
        raise BackupError(f"у кластері є власні табличні простори або незвична копія ({what}): не підтримується")
    data = work / "data"
    data.mkdir(mode=0o700)
    with (tars / "base.tar").open("rb") as f:
        _extract_safe(f, data)
    (tars / "base.tar").unlink()   # з -X fetch WAL лежить усередині base.tar
    return data


def _archive_has(out: Path, names: list[str]) -> list[str]:
    have = walarchive.archived(out / "wal")
    return [n for n in names if n not in have]


def run_basebackup(dsn: str, password: str | None, out: Path, recipient: str, *, keep: int = 14, accept_history_change: bool = False,
                   wal_wait_s: float = 90.0, sleep: Callable[[float], None] = time.sleep) -> Manifest:
    """Робить, перевіряє й зберігає одну базову копію. BackupError, якщо доброї копії не вийшло."""
    import psycopg

    check_recipient(recipient)
    if keep < 2:
        raise BackupError("keep: щонайменше 2 базові копії")
    prune_abandoned_bases(out)   # до початку: рештки могли зайняти саме те місце, якого бракує цій копії
    previous = next((m for m in reversed(read_base_manifests(out)) if not m["suspect"]), None)
    created = time.time()
    label = datetime.fromtimestamp(created, UTC).strftime("%Y%m%dT%H%M%S") + f"{int((created % 1) * 1000):03d}Z"
    folder = out / "base" / label
    folder.mkdir(parents=True)
    try:
        with tempfile.TemporaryDirectory(prefix="dw-base-") as tmp:
            work = Path(tmp)
            data = _fetch_base(dsn, password, work)
            finished = time.time()   # з цієї миті копія узгоджена: раніше на неї не відновитись
            label_text = (data / "backup_label").read_text(encoding="utf-8")
            start_lsn, timeline = parse_backup_label(label_text)
            bounds = recovery_bounds(label_text, work / "tar" / "backup_manifest", timeline)
            last_wal = max((p.name for p in (data / "pg_wal").iterdir() if walarchive.SEGMENT.fullmatch(p.name)), default=None)
            if last_wal is None:
                raise BackupError("у базовій копії немає сегментів WAL")
            needed = segments_between(timeline, start_lsn, last_wal)
            enc = folder / ".base.tar.age.partial"
            _encrypt_tree(data, enc, recipient)   # ДО запуску сервера: той дописує в каталог
            enc.chmod(0o600)
            problem: str | None = None
            try:
                with scratch_server(data, work) as (conninfo, scratch_password):
                    info, _, db = _verify_restored(conninfo, scratch_password)
                    try:
                        if not info["chain_ok"]:
                            problem = f"ланцюжок журналу дій зламаний на записі {info['chain_broken_at']}"
                        elif previous is not None and not accept_history_change:
                            problem = _history_problem(db, info, previous)
                    finally:
                        db.close()
            except (psycopg.Error, StoreError, OSError) as e:
                raise BackupError(f"пробне відновлення не вдалося ({type(e).__name__})") from None
        waited = 0.0
        missing = _archive_has(out, needed)
        while missing and waited < wal_wait_s:   # архів дописується приймачем: сегмент закривається щонайбільше за archive_timeout
            sleep(5.0)
            waited += 5.0
            missing = _archive_has(out, needed)
        wal_only = bool(missing) and not problem
        if wal_only:
            problem = f"в архіві WAL ще немає сегментів {missing[0]}..{missing[-1]}: копія без них не відновлюється"
        name = "base.tar.age"
        enc.replace(folder / name)
        manifest: Manifest = {"label": label, "file": name, "created": created, "finished": finished,
                              "suspect": problem is not None, "problem": problem, "wal_only": wal_only,
                              "sha256": sha256_of(folder / name), "size": (folder / name).stat().st_size, "recipient": recipient,
                              "start_lsn": start_lsn, "timeline": timeline, "last_wal": last_wal, **bounds,
                              "audit_rows": info["audit_rows"], "audit_head": info["audit_head"], "rows": info["rows"]}
        (folder / "manifest.json.tmp").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
        (folder / "manifest.json.tmp").replace(folder / "manifest.json")
    except BaseException:
        if not (folder / "manifest.json").exists():
            shutil.rmtree(folder, ignore_errors=True)   # недописана копія не лишається в каталозі
        raise
    prune_unusable_bases(out)
    if problem:
        raise BackupError(f"{problem}. Стан збережено як base/{label}; старі копії не видалено")
    prune_bases(out, keep)
    return manifest


def check_base_fresh(out: Path, max_age_hours: float, now: float | None = None) -> Manifest:
    """Для моніторингу: найновіша базова копія добра, не застаріла, файл цілий."""
    manifests = read_base_manifests(out)
    if not manifests:
        raise BackupError("базових копій немає")
    latest = manifests[-1]
    if latest["suspect"]:
        raise BackupError(f"найновіша базова копія підозріла: {latest.get('problem') or latest['label']}")
    age = ((time.time() if now is None else now) - latest["created"]) / 3600
    if age > max_age_hours:
        raise BackupError(f"найновіша базова копія застаріла: їй {age:.1f} год, межа {max_age_hours:g}")
    path = out / "base" / latest["label"] / latest["file"]
    if not path.is_file() or sha256_of(path) != latest.get("sha256"):
        raise BackupError(f"файл базової копії {latest['label']} відсутній або пошкоджений")
    return latest


def describe(m: dict[str, Any]) -> str:
    return f"base/{m['label']} (з {m['start_lsn']}, лінія {m['timeline']}, {m['size']} байт), записів журналу дій {m['audit_rows']}"


SAFE_PATH = re.compile(r"[A-Za-z0-9_./:\\-]+")
RESTORE_SCRIPT = """#!/bin/sh
# restore_command для PITR: розшифровує сегмент WAL (чи файл історії) з архіву. Використання: restore-wal.sh %f %p
f="$1"; p="$2"; tl="$(printf '%s' "$f" | cut -c1-8)"
src="{archive}/$tl/$f.age"
[ -f "$src" ] || src="{archive}/$tl/$f.partial.age"   # відкритий сегмент старої часової лінії, що лишився після перемикання
[ -f "$src" ] || exit 1
age --decrypt -i "{key}" -o "$p.gz" "$src" && gzip -dc "$p.gz" > "$p"   # у конвеєрі загубився б код age
rc=$?; rm -f "$p.gz"; exit $rc
"""


def _wal_end(out: Path) -> float:
    ends = []
    for meta in (out / "wal").glob("*/*.age.json"):
        try:
            ends.append(float(json.loads(meta.read_text(encoding="utf-8"))["created"]))
        except (OSError, ValueError, KeyError, TypeError) as e:
            raise BackupError(f"пошкоджений опис файлу архіву WAL {meta.name}") from e
    if not ends:
        raise BackupError("архіву WAL немає")
    return max(ends)


def pick_base(out: Path, target: datetime, label: str = "auto") -> Manifest:
    """Базова копія для відновлення на мить target: за міткою, або (auto) найновіша добра, зроблена до цієї миті."""
    good = [m for m in read_base_manifests(out) if not m["suspect"]]
    if label != "auto":
        found = next((m for m in good if m["label"] == label), None)
        if found is None:
            raise BackupError(f"доброї базової копії {label} немає")
        chosen = found
    else:
        earlier = [m for m in good if m["finished"] <= target.timestamp()]
        if not earlier:
            raise BackupError("жодна добра базова копія не зроблена до цієї миті")
        chosen = earlier[-1]
    if target.timestamp() < chosen["finished"]:
        raise BackupError(f"мить {target.isoformat()} раніше за кінець базової копії {chosen['label']}")
    return chosen


def pitr_restore(out: Path, target: datetime, key_file: Path, into: Path, *, base: str = "auto") -> dict[str, Any]:
    """Збирає каталог даних для відновлення на мить target. Нічого не запускає й не чіпає працюючий кластер.
    Запускати там, де є приватний ключ age (офлайн-машина). Недописаний результат не лишається."""
    if target.tzinfo is None:
        raise BackupError("мить відновлення потрібна з часовим поясом, напр. 2026-12-06T16:30:00Z")
    into = into.resolve()   # PostgreSQL читає відносні шляхи з конфігу від каталогу даних, а не від того, де запускали
    for p in (out, key_file, into):
        if not SAFE_PATH.fullmatch(str(p.resolve())):
            raise BackupError(f"шлях {p} має символи, яких тут не приймаємо (пробіли, лапки): оберіть простіший")
    if into.exists() and (not into.is_dir() or any(into.iterdir())):
        raise BackupError(f"{into} уже існує й не порожній")
    if not key_file.is_file():
        raise BackupError("файл приватного ключа age не знайдено")
    chosen = pick_base(out, target, base)
    if target.timestamp() > _wal_end(out):
        raise BackupError(f"архів WAL закінчується раніше за {target.isoformat()}: відновити на цю мить неможливо")
    archive = (out / "wal").resolve()
    work = into.with_name(into.name + ".partial")
    if work.exists():
        raise BackupError(f"{work} лишився від попередньої спроби: приберіть його")
    script = into.with_name(into.name + "-restore-wal.sh")
    sock = into.with_name(into.name + ".sock")   # окремий закритий каталог для сокета, не /tmp
    try:
        work.mkdir(parents=True, mode=0o700)
        age = subprocess.Popen(["age", "--decrypt", "-i", str(key_file), str(out / "base" / chosen["label"] / chosen["file"])],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        assert age.stdout is not None
        bad: BackupError | None = None
        try:
            _extract_safe(age.stdout, work)
        except BackupError as e:
            bad = e
            if age.poll() is None:
                age.kill()   # розпакування відхилило вміст, а age ще пише: зупиняємо
        age_err = age.stderr.read() if age.stderr else b""
        age.wait()
        if bad is not None:
            if age.returncode not in (0, -9):   # age сам упав (напр., не той ключ): це важливіше за порожній потік
                raise BackupError(f"розшифрувати базову копію не вдалось: {age_err.decode(errors='replace').strip()[-300:]}") from None
            raise bad
        if age.returncode != 0:
            raise BackupError(f"розшифрувати базову копію не вдалось: {age_err.decode(errors='replace').strip()[-300:]}")
        sock.mkdir(mode=0o700, exist_ok=True)
        sock.chmod(0o700)
        _write_fresh(script, RESTORE_SCRIPT.format(archive=archive, key=key_file.resolve()))
        script.chmod(0o700)
        for stale in ("postgresql.conf", "postgresql.auto.conf", "pg_hba.conf", "pg_ident.conf", "postmaster.pid", "standby.signal",
                      "recovery.conf", "recovery.signal"):
            (work / stale).unlink(missing_ok=True)
        _write_fresh(work / "postgresql.conf",
                     f"listen_addresses = ''\nunix_socket_directories = '{sock}'\nunix_socket_permissions = 0700\nssl = off\n"
                     "archive_mode = off\nshared_preload_libraries = ''\nhot_standby = off\n")
        when = target.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f+00")   # з дробом: інакше мить стала б ранішою за кінець копії
        _write_fresh(work / "postgresql.auto.conf",
                     f"restore_command = '{script} %f %p'\nrecovery_target_time = '{when}'\nrecovery_target_action = 'promote'\n"
                     "recovery_target_timeline = 'latest'\n")
        user = getpass.getuser()
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", user):
            raise BackupError("імʼя користувача ОС має незвичні символи")
        _write_fresh(work / "pg_hba.conf", "local all postgres peer map=restore\n")   # лише цей користувач ОС і лише як postgres
        _write_fresh(work / "pg_ident.conf", f"restore {user} postgres\n")
        _write_fresh(work / "recovery.signal", "")
        work.chmod(0o700)
        work.rename(into)
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        shutil.rmtree(sock, ignore_errors=True)
        script.unlink(missing_ok=True)
        raise
    return {"base": chosen["label"], "target": when, "datadir": str(into), "script": str(script), "socket_dir": str(sock),
            "start": f"pg_ctl -D {into} -w start   # потім: psql -h {sock} -U postgres"}
