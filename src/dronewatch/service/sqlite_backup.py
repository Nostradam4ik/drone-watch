"""Резервна копія бази SQLite, поки сервіс працює (`dronewatch-backup run --db`).

Просте копіювання файлу живої бази дає зіпсовану копію. `Connection.backup()` теж не годиться: за один крок він тримає замок
увесь час копіювання (хвилину на гігабайти), і записи сервісу падають із «database is locked», а малими кроками починає спочатку
після кожного чужого запису, тобто не закінчується ніколи. Тому тут дві частини:

1. Усе, крім записів відтворення: одна транзакція, отже один стан бази. Це малі рядки; довше за SNAPSHOT_LIMIT_S замок
   відпускаємо й пробуємо ще раз.
2. Записи відтворення (майже весь обсяг файлу): малими шматками з паузами, лише до тривог, що вже були в мить 1.

Прочитане з бази йде спершу в памʼять і лише потім, коли замок відпущено, на диск копій: повільний диск копій сервісу не тримає.
Твердої межі все ж нема: якщо зависне читання з диска самої бази, замок чекатиме разом із ним.

Далі як у PostgreSQL: перевірка копії, журнал продовжує попередній, шифрування age."""
import contextlib
import os
import re
import secrets
import shutil
import sqlite3
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import IO

from dronewatch.service import backup
from dronewatch.service.audit import AuditEntry, AuditError, AuditLog
from dronewatch.service.backup import BackupError, Manifest
from dronewatch.service.schema import ensure_replay_schema, ensure_schema
from dronewatch.service.store import STORE_ERRORS, SqliteStore, as_db

REQUIRED_TABLES = ("incidents", "incident_reviews", "audit_log")
BULK = "incident_replays"
SNAPSHOT_LIMIT_S = 2.0   # сервіс чекає на замок 5 с (типове для sqlite3), потім його запис падає
SNAPSHOT_TRIES = 5       # перша спроба прогріває кеш диска, наступні швидші
RETRY_PAUSE_S = 2.0
CHUNK_S = 0.05           # бажана тривалість читання шматка записів відтворення
CHUNK_ROWS = 200
PAGE_LIMIT = 4096          # сторінка бази в памʼяті (типова для SQLite)
WORK_AREA = "dronewatch-sqlite-backup"
LOCK_NAME = re.compile(r"run-[0-9a-f]{16}\.lock")
LOCK_MARK = b"dronewatch-backup run --db\n"
UNLINK_TRIES, UNLINK_PAUSE_S = 5, 0.5
# Найбільший номер тривоги, виданий до миті копії. Номери не повторюються (AUTOINCREMENT), тож більший номер = новіша тривога
LAST_INCIDENT = ("SELECT max(COALESCE((SELECT seq FROM main.sqlite_sequence WHERE name = 'incidents'), 0), "
                 "COALESCE((SELECT max(id) FROM main.incidents), 0))")
RESERVE_BYTES = 200 * 2**20   # стільки місця мусить лишитись сервісу: повний диск зупинив би запис тривог


class _LockTooLong(Exception):
    pass


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _free(path: Path) -> int:
    return shutil.disk_usage(path).free


def _need_room(path: Path, need: int) -> None:
    if _free(path) < need + RESERVE_BYTES:
        raise BackupError(f"замало місця в {path}: треба {(need + RESERVE_BYTES) // 2**20} МБ")


def _before_write() -> None:
    """Місце для тестів: тут база вже вільна, а запис на диск копій ще попереду."""


def _try_lock(f: IO[bytes]) -> bool:
    try:
        if sys.platform == "win32":
            import msvcrt

            f.seek(1024)   # байт поза міткою: замкнений байт у Windows не прочитати
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _mine(info: os.stat_result) -> bool:
    return sys.platform == "win32" or info.st_uid == os.geteuid()


def _is_own_folder(path: Path) -> bool:
    """Справжній каталог, не посилання. Junction у Windows має вигляд каталогу, його видає мітка (біт «заміняє іншу назву»)."""
    info = path.lstat()
    return stat.S_ISDIR(info.st_mode) and _mine(info) and not getattr(info, "st_reparse_tag", 0) & 0x20000000


@contextlib.contextmanager
def _work_area(root: Path | None) -> Iterator[tuple[Path, int | None]]:
    """Каталог лише для наших запусків, 0700: (шлях, відкритий каталог). У спільному /tmp під цією назвою могли підкласти посилання.
    На POSIX усе далі йде через відкритий каталог, тож підміна назви посеред роботи нікуди не заведе. У Windows такого нема, зате
    каталог не можна перейменувати, поки в ньому відкрито файл: там перевіряємо ще раз, уже тримаючи замок."""
    root = (Path(tempfile.gettempdir()) if root is None else root).resolve()
    area = root / WORK_AREA
    if sys.platform != "win32":   # SQLite відкриває копію за шляхом: ніхто інший не має змоги перейменувати щось на ньому
        for folder in reversed((root, *root.parents)):   # згори вниз: у перевіреному каталозі вже ніхто нічого не підмінить
            info = folder.lstat()   # шлях уже без посилань; якщо посилання зʼявилось, його щойно підклали
            shared = info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX
            if not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.geteuid()) or shared:
                raise BackupError(f"у {folder} можуть писати інші: незашифровану копію не можна класти ні туди, ні глибше, "
                                  "задайте інший --work-dir")
    with contextlib.suppress(FileExistsError):
        area.mkdir(mode=0o700)
    wrong = BackupError(f"робочий каталог {area} не наш: приберіть його або задайте інший --work-dir")
    if not _is_own_folder(area):
        raise wrong
    if sys.platform == "win32":
        yield area, None
        return
    fd = os.open(area, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if not _mine(os.fstat(fd)) or os.fstat(fd).st_mode & 0o077:
            raise wrong
        yield area, fd
    finally:
        os.close(fd)


def _open(area: Path, fd: int | None, name: str, flags: int) -> IO[bytes]:
    flags |= os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    return os.fdopen(os.open(area / name if fd is None else name, flags, 0o600, dir_fd=fd), "r+b")


def _unlink(area: Path, fd: int | None, name: str) -> None:
    """Стирає саме цю назву в робочому каталозі: посилання зникає само, а не те, на що воно вказує."""
    with contextlib.suppress(FileNotFoundError):
        os.unlink(area / name if fd is None else name, dir_fd=fd)


def _remove_orphans(area: Path, fd: int | None) -> list[str]:
    """Незашифровані копії вбитих запусків. Покинутий запуск = замок з нашою назвою й міткою, якого ніхто не тримає; стирається
    лише файл копії поруч, потім замок. Каталогів ця програма не стирає взагалі.
    Повертає, що стерти не вдалося."""
    problems = []
    for name in os.listdir(area if fd is None else fd):   # noqa: PTH208  (iterdir не вміє відкритий каталог)
        if not LOCK_NAME.fullmatch(name):
            continue
        copy = name.removesuffix(".lock") + ".db"
        try:
            with _open(area, fd, name, 0) as f:
                if not _try_lock(f):
                    continue
                f.seek(0)
                if f.read(len(LOCK_MARK) + 1) != LOCK_MARK or not _is_own_folder(area):
                    continue
                left = _remove_copy(area, fd, copy)
            if left is None:
                _unlink(area, fd, name)
            else:   # замок лишається: за ним цю копію впізнає наступний запуск
                problems.append(left)
        except FileNotFoundError:   # запуск щойно закінчився сам
            continue
        except OSError as e:
            print(f"увага: не вдалося перевірити залишок {area / name}: {e.strerror}", file=sys.stderr)
    return problems


def _remove_copy(area: Path, fd: int | None, name: str) -> str | None:
    """Чому копію не стерто, або None. Файл може на мить тримати антивірус, тож пробуємо кілька разів."""
    why = None
    for attempt in range(UNLINK_TRIES):
        if attempt:
            time.sleep(UNLINK_PAUSE_S)
        try:
            _unlink(area, fd, name)
            return None
        except OSError as e:
            why = f"незашифрована копія {area / name} не стирається: {e.strerror}. Її прибере наступний запуск"
    return why


@contextlib.contextmanager
def _workspace(root: Path | None) -> Iterator[Path]:
    """Порожній файл для незашифрованої копії. Замок лежить поруч: з'являється раніше за копію, зникає лише коли її вже нема."""
    with _work_area(root) as (area, fd):
        problems = _remove_orphans(area, fd)
        run = f"run-{secrets.token_hex(8)}"
        lock, copy = run + ".lock", run + ".db"
        left = None
        held = _open(area, fd, lock, os.O_CREAT | os.O_EXCL)   # зайнята назва: помилка ще до будь-якого стирання
        try:
            with held:
                for _ in range(100):   # інший запуск міг саме заглядати в цей замок
                    if _try_lock(held):
                        break
                    time.sleep(0.01)
                else:
                    raise BackupError(f"не вдалося взяти замок {area / lock}")
                held.seek(0)
                held.write(LOCK_MARK)   # мітка вже під замком: запуск без неї ще не має чого прибирати
                held.flush()
                _open(area, fd, copy, os.O_CREAT | os.O_EXCL).close()
                try:
                    yield area / copy
                finally:
                    left = _remove_copy(area, fd, copy)
        finally:
            if left is None:   # копії нема, то й замок не потрібен; якщо його саме взяв інший запуск, той і прибере
                with contextlib.suppress(OSError):
                    _unlink(area, fd, lock)
            else:
                problems.append(left)
            for problem in problems:
                print(f"увага: {problem}", file=sys.stderr)
        if problems:   # сюди доходимо лише без іншої помилки: її причину не ховаємо
            raise BackupError("; ".join(problems))


def _attach(conn: sqlite3.Connection, source: Path) -> None:
    conn.execute("ATTACH ? AS src", (f"{source.resolve().as_uri()}?mode=ro",))


def _snapshot(conn: sqlite3.Connection) -> tuple[list[str], int | None]:
    """Мить копії: усі таблиці, крім BULK, з `src` у базу в памʼяті однією транзакцією.
    (індекси й тригери на потім, останній рядок BULK або None)."""
    started = time.monotonic()
    conn.set_progress_handler(lambda: time.monotonic() - started > SNAPSHOT_LIMIT_S, 1000)
    try:
        conn.execute("BEGIN")
        schema = conn.execute("SELECT type, name, sql FROM src.sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite\\_%' "
                              "ESCAPE '\\'").fetchall()
        last = None
        for kind, name, sql in schema:
            if kind != "table":
                continue
            conn.execute(sql)
            if name == BULK:
                last = conn.execute(f"SELECT max(rowid) FROM src.{_q(name)}").fetchone()[0]
            else:
                conn.execute(f"INSERT INTO main.{_q(name)} SELECT * FROM src.{_q(name)}")
        if conn.execute("SELECT 1 FROM src.sqlite_master WHERE name = 'sqlite_sequence'").fetchone():
            conn.execute("DELETE FROM main.sqlite_sequence")   # лічильники: за ними видно стертий кінець журналу
            conn.execute("INSERT INTO main.sqlite_sequence SELECT * FROM src.sqlite_sequence")
        version = int(conn.execute("PRAGMA src.user_version").fetchone()[0])
        conn.execute("COMMIT")
    except sqlite3.OperationalError as e:
        if e.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT:
            raise _LockTooLong from None
        raise
    finally:
        conn.set_progress_handler(None, 0)
    conn.execute(f"PRAGMA main.user_version = {version}")
    return [sql for kind, _, sql in schema if kind != "table"], last


def _copy_bulk(conn: sqlite3.Connection, last: int, folder: Path) -> None:
    """Записи відтворення до рядка `last` шматками, лише для тривог до миті копії: після чищення SQLite віддає старий rowid новому
    запису. Кожне читання окреме, тож між ними сервіс пише вільно; стерте тим часом просто не потрапить у копію."""
    name, done, size = _q(BULK), None, 20
    newest = int(conn.execute(LAST_INCIDENT).fetchone()[0])
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute(f"CREATE TEMP TABLE chunk AS SELECT * FROM src.{name} WHERE 0")
    while True:
        started = time.monotonic()
        lower = "" if done is None else f"rowid > {done} AND "
        upto = conn.execute(f"SELECT max(rowid) FROM (SELECT rowid FROM src.{name} WHERE {lower}rowid <= {last} "
                            f"ORDER BY rowid LIMIT {size})").fetchone()[0]
        if upto is None:
            break
        conn.execute(f"INSERT INTO temp.chunk SELECT * FROM src.{name} WHERE {lower}rowid <= {upto} "
                     f"AND incident_id <= {newest}")
        done, took = upto, time.monotonic() - started
        _before_write()
        # шматок у памʼяті займає не менше, ніж займе на диску (плюс індекс): місце перевіряємо до запису, а не після
        _need_room(folder, int(conn.execute("PRAGMA temp.page_count").fetchone()[0]) * PAGE_LIMIT + 2**16)
        conn.execute(f"INSERT INTO main.{name} SELECT * FROM temp.chunk")
        conn.execute("DELETE FROM temp.chunk")
        size = max(1, size // 2) if took > CHUNK_S else min(CHUNK_ROWS, size * 2) if took < CHUNK_S / 4 else size
        time.sleep(max(0.002, took))   # щонайменше половину часу база вільна
    conn.execute("DROP TABLE temp.chunk")


def _take_snapshot(source: Path) -> tuple[sqlite3.Connection, list[str], int | None]:
    for attempt in range(SNAPSHOT_TRIES):
        if attempt:
            time.sleep(RETRY_PAUSE_S)
        memory = sqlite3.connect("file::memory:", uri=True, isolation_level=None, timeout=30)
        try:
            _attach(memory, source)
            later, last = _snapshot(memory)
            memory.execute("DETACH src")
            return memory, later, last
        except _LockTooLong:
            memory.close()
        except BaseException:
            memory.close()
            raise
    raise BackupError(f"мить копії не вклалась у {SNAPSHOT_LIMIT_S:g} с за {SNAPSHOT_TRIES} спроб: далі тримати замок не можна, "
                      "бо сервіс не зможе записати тривогу. Повторіть, коли диск вільніший")


def copy_live(source: Path, target: Path, *, replays: bool = True) -> None:
    """Узгоджена копія `source` у порожній файл `target`, поки інший процес пише в `source`. Файл уже мусить бути: якщо каталог
    підмінили, SQLite має впасти, а не створити копію там, де її ніхто не прибере."""
    memory, later, last = _take_snapshot(source)
    with contextlib.closing(memory), contextlib.closing(sqlite3.connect(f"{target.as_uri()}?mode=rw", uri=True,
                                                                        isolation_level=None, timeout=30)) as conn:
        pages, page = (int(memory.execute(f"PRAGMA {p}").fetchone()[0]) for p in ("page_count", "page_size"))
        _need_room(target.parent, pages * page)
        _before_write()
        conn.execute("PRAGMA journal_mode = OFF")   # копія тимчасова: журнал і fsync їй не потрібні
        conn.execute("PRAGMA synchronous = OFF")
        memory.backup(conn)
        if replays and last is not None:
            _attach(conn, source)
            _copy_bulk(conn, last, target.parent)
            conn.execute("DETACH src")
        _need_room(target.parent, pages * page)   # індекси не більші за самі таблиці
        for sql in later:   # після даних: так швидше, і тригери журналу не заважають його заповнити
            conn.execute(sql)
    _need_room(target.parent, 0)


TRIAL_ROW = {"level": "CRITICAL", "zone": "z", "status": "new", "sensors": "radar", "by": "operator", "note": ""}


def _check_usable(plain: sqlite3.Connection) -> None:
    """Чи зможе сервіс працювати на такій базі. На порожній базі з тією самою схемою робить те, що сервіс при старті (міграції теж),
    і пише в кожну його таблицю так, як він: номер рядка дає сама база."""
    named = "name NOT LIKE 'sqlite\\_%' ESCAPE '\\'"
    with contextlib.closing(sqlite3.connect(":memory:")) as want, contextlib.closing(sqlite3.connect(":memory:")) as trial:
        for (sql,) in plain.execute(f"SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND {named} ORDER BY type <> 'table'"):
            trial.execute(sql)
        for conn in (want, trial):
            ensure_schema(as_db(conn))
            ensure_replay_schema(as_db(conn))
        log = AuditLog(trial, threading.Lock())   # сама створює таблицю журналу, якщо її нема
        for table, sql in want.execute(f"SELECT name, sql FROM sqlite_master WHERE type = 'table' AND {named}").fetchall():
            info = want.execute(f"PRAGMA table_info({_q(table)})").fetchall()
            numbered = "AUTOINCREMENT" in sql
            columns = [c[1] for c in info if not (numbered and c[5])]
            row = [TRIAL_ROW.get(c, 1) for c in columns]
            try:
                insert = f"INSERT INTO {_q(table)} ({', '.join(map(_q, columns))}) VALUES ({', '.join('?' * len(columns))})"
                if not numbered:   # такі таблиці сервіс пише через ON CONFLICT: ключ мусить бути ключем
                    key = next(c[1] for c in info if c[5])
                    insert += f" ON CONFLICT ({_q(key)}) DO UPDATE SET {_q(columns[-1])} = excluded.{_q(columns[-1])}"
                trial.execute(insert, row)
                trial.execute(insert, row)
                if numbered:
                    ids = [r[0] for r in trial.execute(f"SELECT id FROM {_q(table)} ORDER BY id")]
                    seq = trial.execute("SELECT seq FROM sqlite_sequence WHERE name = ?", (table,)).fetchone()
                    if ids != [1, 2] or seq != (2,):
                        raise BackupError(f"таблиця {table} не нумерує рядки сама")
            except sqlite3.Error as e:
                raise BackupError(f"таблиця {table}: {e}") from e
        try:
            for _ in range(2):
                log.append(AuditEntry(user="u", role="admin", action="review", target="1", result="ok", ip="127.0.0.1"))
        except AuditError as e:
            raise BackupError(f"журнал дій не приймає нових записів: {e}") from e
        chain = log.verify()
        if not chain.ok or chain.rows != 2:
            raise BackupError("журнал дій не приймає нових записів")


def _inspect(plain: Path, previous: Manifest | None, accept_history_change: bool) -> tuple[Manifest, str | None]:
    db = SqliteStore(str(plain)).connect(readonly=True)
    try:
        found = db.execute("PRAGMA integrity_check(1)").fetchone()[0]
        if found != "ok":
            raise BackupError(f"копія не пройшла перевірку цілісності: {found}")
        info, _ = backup.copy_facts(db, REQUIRED_TABLES)
        # Спершу журнал: зламана таблиця не має сховати підроблену історію. Будь-яка з цих бід лишає копію-доказ
        problem = backup.copy_problem(db, info, previous, accept_history_change)
        if problem is None:
            with contextlib.closing(sqlite3.connect(f"{plain.as_uri()}?mode=ro", uri=True)) as conn:
                try:
                    _check_usable(conn)
                except (BackupError, *STORE_ERRORS) as e:
                    problem = f"сервіс не зможе працювати на цій базі: {e}"
        if problem is None and db.columns(BULK) and db.execute(
                f"SELECT 1 FROM {BULK} WHERE incident_id > ({LAST_INCIDENT}) LIMIT 1").fetchone():
            problem = "у копії є запис відтворення тривоги, якої ще не було"
        return info, problem
    finally:
        db.close()


def run_sqlite_backup(source: Path, out: Path, recipient: str, *, keep: int = 14, replays: bool = True,
                      work_dir: Path | None = None, accept_history_change: bool = False) -> Manifest:
    """Робить, перевіряє, шифрує й зберігає одну копію. `work_dir`: де на час роботи лежить НЕзашифрована копія."""
    if not source.is_file():
        raise BackupError(f"файлу бази немає: {source}")
    previous = backup.begin(out, recipient, keep, "sqlite")
    created = time.time()
    try:
        with _workspace(work_dir) as plain:
            size = source.stat().st_size if replays else 0
            _need_room(plain.parent, size)
            _need_room(out, size)
            copy_live(source, plain, replays=replays)
            info, problem = _inspect(plain, previous, accept_history_change)
            _need_room(out, plain.stat().st_size * 1001 // 1000 + 4096)   # age додає 16 байт на кожні 64 КБ
            manifest = backup.save_copy(plain, out, recipient, created, "sqlite", {**info, "replays": replays}, problem)
            backup.prune(out, keep)
    except (sqlite3.Error, *STORE_ERRORS) as e:
        raise BackupError(f"не вдалося скопіювати базу: {e}") from e
    except OSError as e:
        raise BackupError(f"не вдалося записати копію: {e.strerror or type(e).__name__}") from e
    return manifest
