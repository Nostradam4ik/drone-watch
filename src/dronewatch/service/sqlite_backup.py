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
import errno
import os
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
from dronewatch.service.audit import AuditLog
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
WORK_PREFIX = "dw-sqlite-"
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

            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _open_own_lock(path: Path) -> IO[bytes]:
    """У спільному /tmp замість замка могли підкласти посилання чи канал: відкриваємо лише свій звичайний файл."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), 0o600)
    f = os.fdopen(fd, "r+b")
    if not stat.S_ISREG(os.fstat(fd).st_mode) or not _mine(os.fstat(fd)):
        f.close()
        raise PermissionError(errno.EPERM, "замок не наш")
    return f


def _mine(info: os.stat_result) -> bool:
    return sys.platform == "win32" or info.st_uid == os.geteuid()


def _remove_orphans(root: Path) -> None:
    """Незашифровані залишки вбитих запусків. Замок живого запуску зайнятий, тож його каталог лишається."""
    for left in root.glob(WORK_PREFIX + "*"):
        lock = left.with_name(left.name + ".lock")
        try:
            info = left.lstat()
            if not stat.S_ISDIR(info.st_mode) or not _mine(info):
                continue
            with _open_own_lock(lock) as f:
                if not _try_lock(f):
                    continue
                shutil.rmtree(left)
            lock.unlink(missing_ok=True)
        except OSError as e:   # напр. чужий каталог у спільному /tmp: копію це не спиняє
            print(f"увага: не вдалося прибрати незашифрований залишок {left}: {e.strerror}", file=sys.stderr)


@contextlib.contextmanager
def _workspace(root: Path | None) -> Iterator[Path]:
    """Свій каталог 0700 на один запуск. Замок лежить поруч і береться ДО створення каталогу: інший запуск не сплутає їх із залишком."""
    root = (Path(tempfile.gettempdir()) if root is None else root).resolve()
    _remove_orphans(root)
    fd, name = tempfile.mkstemp(prefix=WORK_PREFIX, suffix=".lock", dir=root)
    lock, work = Path(name), Path(name.removesuffix(".lock"))
    try:
        with os.fdopen(fd, "ab") as f:
            if not _try_lock(f):
                raise BackupError(f"не вдалося взяти замок {lock}")
            work.mkdir(mode=0o700)
            try:
                yield work
            finally:
                shutil.rmtree(work)
    finally:
        lock.unlink(missing_ok=True)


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
        _need_room(folder, 0)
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
    """Узгоджена копія `source` у новий файл `target`, поки інший процес пише в `source`."""
    memory, later, last = _take_snapshot(source)
    with contextlib.closing(memory), contextlib.closing(sqlite3.connect(target.as_uri(), uri=True, isolation_level=None,
                                                                        timeout=30)) as conn:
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
        for sql in later:   # після даних: так швидше, і тригери журналу не заважають його заповнити
            conn.execute(sql)
    _need_room(target.parent, 0)


def _check_usable(plain: sqlite3.Connection) -> None:
    """Чи зможе сервіс працювати на такій базі. На порожній базі з тією самою схемою робить те, що сервіс при старті (міграції теж),
    і пише по рядку в кожну його таблицю."""
    with contextlib.closing(sqlite3.connect(":memory:")) as want, contextlib.closing(sqlite3.connect(":memory:")) as trial:
        for (sql,) in plain.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' "
                                    "ORDER BY type <> 'table'"):
            trial.execute(sql)
        for conn in (want, trial):
            ensure_schema(as_db(conn))
            ensure_replay_schema(as_db(conn))
            AuditLog(conn, threading.Lock())
        for (table,) in want.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\'"):
            columns = [row[1] for row in want.execute(f"PRAGMA table_info({_q(table)})")]
            try:
                trial.execute(f"INSERT INTO {_q(table)} ({', '.join(map(_q, columns))}) VALUES ({', '.join('1' * len(columns))})")
            except sqlite3.Error as e:
                raise BackupError(f"таблиця {table}: {e}") from e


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
        with _workspace(work_dir) as work:
            size = source.stat().st_size if replays else 0
            _need_room(work, size)
            _need_room(out, size)
            plain = work / "copy.db"
            copy_live(source, plain, replays=replays)
            info, problem = _inspect(plain, previous, accept_history_change)
            _need_room(out, plain.stat().st_size)
            manifest = backup.save_copy(plain, out, recipient, created, "sqlite", {**info, "replays": replays}, problem)
    except (sqlite3.Error, *STORE_ERRORS) as e:
        raise BackupError(f"не вдалося скопіювати базу: {e}") from e
    except OSError as e:
        raise BackupError(f"не вдалося записати копію: {e.strerror or type(e).__name__}") from e
    backup.prune(out, keep)
    return manifest
